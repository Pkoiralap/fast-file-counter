#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include <Python.h>
#include <dirent.h>
#include <fcntl.h>
#include <fnmatch.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

#ifdef __linux__
#include <sys/syscall.h>
#define BUF_SIZE (128 * 1024)

struct linux_dirent64 {
    ino64_t        d_ino;
    off64_t        d_off;
    unsigned short d_reclen;
    unsigned char  d_type;
    char           d_name[];
};
#endif

#define INITIAL_QUEUE_CAPACITY 262144
#define THREAD_BUF_SIZE (64 * 1024)
#define MAX_IGNORE_PATTERNS 256

typedef struct {
    char *path;
} WorkItem;

typedef struct {
    WorkItem *items;
    int head;
    int tail;
    int count;
    int capacity;
    int active_workers;
    int shutdown;
    pthread_mutex_t lock;
    pthread_cond_t cond;
} WorkQueue;

typedef struct {
    char buf[THREAD_BUF_SIZE];
    int len;
} ThreadWriteBuf;

WorkQueue g_queue;
atomic_long g_total_files = 0;
atomic_long g_total_dirs = 0;
atomic_long g_total_ignored = 0;
uid_t g_target_uid = (uid_t)-1;
int g_num_threads = 1;
int g_show_progress = 0;
int g_list_mode = 0;
int g_dump_type = 0; // 0 = files only (default), 1 = directories only, 2 = all, 3 = tagged
int g_out_fd = -1;
atomic_int g_done = 0;
pthread_mutex_t g_prog_lock = PTHREAD_MUTEX_INITIALIZER;
pthread_cond_t g_prog_cond = PTHREAD_COND_INITIALIZER;
pthread_mutex_t g_out_lock = PTHREAD_MUTEX_INITIALIZER;

char *g_ignore_patterns[MAX_IGNORE_PATTERNS];
int g_num_ignores = 0;

static void init_ignore_patterns(const char *ignore_str) {
    g_num_ignores = 0;
    if (!ignore_str || strlen(ignore_str) == 0) return;

    char *copy = strdup(ignore_str);
    char *token = strtok(copy, ",");
    while (token != NULL && g_num_ignores < MAX_IGNORE_PATTERNS) {
        while (*token == ' ' || *token == '\t') token++;
        char *end = token + strlen(token) - 1;
        while (end > token && (*end == ' ' || *end == '\t')) {
            *end = '\0';
            end--;
        }
        if (strlen(token) > 0) {
            g_ignore_patterns[g_num_ignores++] = strdup(token);
        }
        token = strtok(NULL, ",");
    }
    free(copy);
}

static void free_ignore_patterns(void) {
    for (int i = 0; i < g_num_ignores; i++) {
        free(g_ignore_patterns[i]);
        g_ignore_patterns[i] = NULL;
    }
    g_num_ignores = 0;
}

static inline int is_path_ignored(const char *child_path, const char *d_name) {
    if (g_num_ignores == 0) return 0;
    for (int i = 0; i < g_num_ignores; i++) {
        const char *pat = g_ignore_patterns[i];
        if (fnmatch(pat, child_path, 0) == 0) return 1;
        if (fnmatch(pat, d_name, 0) == 0) return 1;
    }
    return 0;
}

void queue_init(WorkQueue *q, int initial_capacity) {
    q->capacity = initial_capacity;
    q->items = malloc(sizeof(WorkItem) * q->capacity);
    q->head = 0;
    q->tail = 0;
    q->count = 0;
    q->active_workers = 0;
    q->shutdown = 0;
    pthread_mutex_init(&q->lock, NULL);
    pthread_cond_init(&q->cond, NULL);
}

void queue_free(WorkQueue *q) {
    for (int i = 0; i < q->count; i++) {
        free(q->items[(q->head + i) % q->capacity].path);
    }
    free(q->items);
    pthread_mutex_destroy(&q->lock);
    pthread_cond_destroy(&q->cond);
}

void queue_push(WorkQueue *q, const char *path) {
    pthread_mutex_lock(&q->lock);

    if (q->count == q->capacity) {
        int new_capacity = q->capacity * 2;
        WorkItem *new_items = malloc(sizeof(WorkItem) * new_capacity);
        for (int i = 0; i < q->count; i++) {
            new_items[i] = q->items[(q->head + i) % q->capacity];
        }
        free(q->items);
        q->items = new_items;
        q->head = 0;
        q->tail = q->count;
        q->capacity = new_capacity;
    }

    q->items[q->tail].path = strdup(path);
    q->tail = (q->tail + 1) % q->capacity;
    q->count++;
    pthread_cond_signal(&q->cond);

    pthread_mutex_unlock(&q->lock);
}

int queue_pop(WorkQueue *q, char **path) {
    pthread_mutex_lock(&q->lock);

    while (q->count == 0) {
        if (q->active_workers == 0 || q->shutdown) {
            q->shutdown = 1;
            pthread_cond_broadcast(&q->cond);
            pthread_mutex_unlock(&q->lock);
            return 0;
        }
        pthread_cond_wait(&q->cond, &q->lock);
    }

    *path = q->items[q->head].path;
    q->head = (q->head + 1) % q->capacity;
    q->count--;
    q->active_workers++;

    pthread_mutex_unlock(&q->lock);
    return 1;
}

void queue_worker_done(WorkQueue *q) {
    pthread_mutex_lock(&q->lock);
    q->active_workers--;
    if (q->count == 0 && q->active_workers == 0) {
        q->shutdown = 1;
        pthread_cond_broadcast(&q->cond);
    }
    pthread_mutex_unlock(&q->lock);
}

static void flush_write_buf(ThreadWriteBuf *tb) {
    if (tb->len > 0 && g_out_fd >= 0) {
        pthread_mutex_lock(&g_out_lock);
        ssize_t written = 0;
        while (written < tb->len) {
            ssize_t res = write(g_out_fd, tb->buf + written, tb->len - written);
            if (res <= 0) break;
            written += res;
        }
        pthread_mutex_unlock(&g_out_lock);
        tb->len = 0;
    }
}

static inline void write_path(ThreadWriteBuf *tb, const char *path) {
    if (!g_list_mode) return;
    size_t path_len = strlen(path);
    if (tb->len + path_len + 1 >= THREAD_BUF_SIZE) {
        flush_write_buf(tb);
    }
    if (path_len + 1 >= THREAD_BUF_SIZE) {
        pthread_mutex_lock(&g_out_lock);
        write(g_out_fd, path, path_len);
        write(g_out_fd, "\n", 1);
        pthread_mutex_unlock(&g_out_lock);
        return;
    }
    memcpy(tb->buf + tb->len, path, path_len);
    tb->len += path_len;
    tb->buf[tb->len++] = '\n';
}

static inline void write_path_tagged(ThreadWriteBuf *tb, char tag, const char *path) {
    if (!g_list_mode) return;
    size_t path_len = strlen(path);
    if (tb->len + path_len + 3 >= THREAD_BUF_SIZE) {
        flush_write_buf(tb);
    }
    if (path_len + 3 >= THREAD_BUF_SIZE) {
        pthread_mutex_lock(&g_out_lock);
        char prefix[2] = {tag, '\t'};
        write(g_out_fd, prefix, 2);
        write(g_out_fd, path, path_len);
        write(g_out_fd, "\n", 1);
        pthread_mutex_unlock(&g_out_lock);
        return;
    }
    tb->buf[tb->len++] = tag;
    tb->buf[tb->len++] = '\t';
    memcpy(tb->buf + tb->len, path, path_len);
    tb->len += path_len;
    tb->buf[tb->len++] = '\n';
}

void process_dir(const char *dir_path, ThreadWriteBuf *tb) {
#ifdef __linux__
    int dir_fd = open(dir_path, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (dir_fd < 0) return; // Skip unreadable directories gracefully

    char buf[BUF_SIZE];
    long nread;

    while (1) {
        nread = syscall(SYS_getdents64, dir_fd, buf, BUF_SIZE);
        if (nread <= 0) break;

        for (long bpos = 0; bpos < nread;) {
            struct linux_dirent64 *d = (struct linux_dirent64 *) (buf + bpos);
            bpos += d->d_reclen;

            // Skip '.' and '..'
            if (d->d_name[0] == '.' && (d->d_name[1] == '\0' || 
               (d->d_name[1] == '.' && d->d_name[2] == '\0'))) {
                continue;
            }

            char child_path[4096];
            snprintf(child_path, sizeof(child_path), "%s/%s", 
                     strcmp(dir_path, "/") == 0 ? "" : dir_path, d->d_name);

            // Check wildcard ignore patterns natively in C
            if (is_path_ignored(child_path, d->d_name)) {
                atomic_fetch_add(&g_total_ignored, 1);
                continue;
            }

            int is_dir = (d->d_type == DT_DIR);

            if (d->d_type == DT_UNKNOWN) {
                struct stat st;
                if (fstatat(dir_fd, d->d_name, &st, AT_SYMLINK_NOFOLLOW) == 0) {
                    is_dir = S_ISDIR(st.st_mode);
                }
            }

            // Construct full path for child directory queuing
            if (is_dir) {
                queue_push(&g_queue, child_path);
            }

            if (g_target_uid != (uid_t)-1) {
                struct stat st;
                if (fstatat(dir_fd, d->d_name, &st, AT_SYMLINK_NOFOLLOW) == 0) {
                    if (st.st_uid != g_target_uid) {
                        continue;
                    }
                } else {
                    continue;
                }
            }

            if (is_dir) {
                atomic_fetch_add(&g_total_dirs, 1);
            } else {
                atomic_fetch_add(&g_total_files, 1);
            }

            if (g_list_mode) {
                if (g_dump_type == 3) {
                    write_path_tagged(tb, is_dir ? 'D' : 'F', child_path);
                } else if ((!is_dir && (g_dump_type == 0 || g_dump_type == 2)) ||
                           (is_dir && (g_dump_type == 1 || g_dump_type == 2))) {
                    write_path(tb, child_path);
                }
            }
        }
    }

    close(dir_fd);
#else
    DIR *dir = opendir(dir_path);
    if (!dir) return; // Skip unreadable directories gracefully

    int dir_fd = dirfd(dir);
    struct dirent *entry;

    while ((entry = readdir(dir)) != NULL) {
        // Skip '.' and '..'
        if (entry->d_name[0] == '.' && (entry->d_name[1] == '\0' || 
           (entry->d_name[1] == '.' && entry->d_name[2] == '\0'))) {
            continue;
        }

        char child_path[4096];
        snprintf(child_path, sizeof(child_path), "%s/%s", 
                 strcmp(dir_path, "/") == 0 ? "" : dir_path, entry->d_name);

        // Check wildcard ignore patterns natively in C
        if (is_path_ignored(child_path, entry->d_name)) {
            atomic_fetch_add(&g_total_ignored, 1);
            continue;
        }

        int is_dir = (entry->d_type == DT_DIR);

        if (entry->d_type == DT_UNKNOWN) {
            struct stat st;
            if (fstatat(dir_fd, entry->d_name, &st, AT_SYMLINK_NOFOLLOW) == 0) {
                is_dir = S_ISDIR(st.st_mode);
            }
        }

        // Construct full path for child directory queuing
        if (is_dir) {
            queue_push(&g_queue, child_path);
        }

        if (g_target_uid != (uid_t)-1) {
            struct stat st;
            if (fstatat(dir_fd, entry->d_name, &st, AT_SYMLINK_NOFOLLOW) == 0) {
                if (st.st_uid != g_target_uid) {
                    continue;
                }
            } else {
                continue;
            }
        }

        if (is_dir) {
            atomic_fetch_add(&g_total_dirs, 1);
        } else {
            atomic_fetch_add(&g_total_files, 1);
        }

        if (g_list_mode) {
            if (g_dump_type == 3) {
                write_path_tagged(tb, is_dir ? 'D' : 'F', child_path);
            } else if ((!is_dir && (g_dump_type == 0 || g_dump_type == 2)) ||
                       (is_dir && (g_dump_type == 1 || g_dump_type == 2))) {
                write_path(tb, child_path);
            }
        }
    }

    closedir(dir);
#endif
}

void* worker_thread(void* arg) {
    ThreadWriteBuf tb;
    tb.len = 0;

    char *dir_path;
    while (queue_pop(&g_queue, &dir_path)) {
        process_dir(dir_path, &tb);
        free(dir_path);
        queue_worker_done(&g_queue);
    }

    flush_write_buf(&tb);
    return NULL;
}

void* progress_thread(void* arg) {
    long last_count = 0;
    struct timespec ts;
    FILE *prog_stream = (g_list_mode && g_out_fd == STDOUT_FILENO) ? stderr : stdout;

    while (1) {
        pthread_mutex_lock(&g_prog_lock);
        clock_gettime(CLOCK_REALTIME, &ts);
        ts.tv_sec += 5;
        pthread_cond_timedwait(&g_prog_cond, &g_prog_lock, &ts);
        int done = atomic_load(&g_done);
        pthread_mutex_unlock(&g_prog_lock);

        if (done) break;

        long current_files = atomic_load(&g_total_files);
        long current_dirs = atomic_load(&g_total_dirs);
        long current_total = current_files + current_dirs;
        long diff = current_total - last_count;
        double rate = diff / 5.0;

        int q_count = g_queue.count;

        fprintf(prog_stream, "[Progress] Counted %ld entries (%ld files, %ld folders) [Queue: %d] [%ld entries/sec]\n", 
               current_total, current_files, current_dirs, q_count, (long)rate);
        fflush(prog_stream);

        last_count = current_total;
    }
    return NULL;
}

static PyObject* py_count_files(PyObject* self, PyObject* args, PyObject* keywds) {
    const char* path;
    int num_threads = 16;
    long target_uid = -1;
    int show_progress = 0;
    int list_files = 0;
    const char* output_file = NULL;
    const char* type_str = NULL;
    const char* ignore_str = NULL;

    static char *kwlist[] = {"path", "threads", "uid", "progress", "list", "output_file", "type", "ignore", NULL};

    if (!PyArg_ParseTupleAndKeywords(args, keywds, "s|ilppzzz", kwlist, &path, &num_threads, &target_uid, &show_progress, &list_files, &output_file, &type_str, &ignore_str)) {
        return NULL;
    }

    // Determine dump type: 0 = files only (default), 1 = directories only, 2 = all, 3 = tagged
    if (type_str == NULL || strcmp(type_str, "f") == 0 || strcmp(type_str, "file") == 0 || strcmp(type_str, "files") == 0) {
        g_dump_type = 0;
    } else if (strcmp(type_str, "d") == 0 || strcmp(type_str, "dir") == 0 || strcmp(type_str, "dirs") == 0 || strcmp(type_str, "folders") == 0) {
        g_dump_type = 1;
    } else if (strcmp(type_str, "all") == 0 || strcmp(type_str, "a") == 0) {
        g_dump_type = 2;
    } else if (strcmp(type_str, "tagged") == 0 || strcmp(type_str, "tag") == 0) {
        g_dump_type = 3;
    } else {
        PyErr_SetString(PyExc_ValueError, "Invalid type option. Choose 'f' (files), 'd' (folders), 'all', or 'tagged'.");
        return NULL;
    }

    init_ignore_patterns(ignore_str);

    // Raise process file descriptor limit
    struct rlimit rl;
    if (getrlimit(RLIMIT_NOFILE, &rl) == 0) {
#ifdef __APPLE__
        rlim_t target = rl.rlim_max;
        if (target > 10240) target = 10240;
        rl.rlim_cur = target;
        setrlimit(RLIMIT_NOFILE, &rl);
#else
        rl.rlim_cur = rl.rlim_max;
        setrlimit(RLIMIT_NOFILE, &rl);
#endif
    }

    int close_fd_on_exit = 0;
    if (output_file != NULL && strlen(output_file) > 0) {
        if (strcmp(output_file, "-") == 0) {
            g_out_fd = STDOUT_FILENO;
            g_list_mode = 1;
            close_fd_on_exit = 0;
        } else {
            g_out_fd = open(output_file, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
            if (g_out_fd < 0) {
                free_ignore_patterns();
                PyErr_SetFromErrno(PyExc_OSError);
                return NULL;
            }
            g_list_mode = 1;
            close_fd_on_exit = 1;
        }
    } else if (list_files) {
        g_out_fd = STDOUT_FILENO;
        g_list_mode = 1;
        close_fd_on_exit = 0;
    } else {
        g_out_fd = -1;
        g_list_mode = 0;
        close_fd_on_exit = 0;
    }

    g_num_threads = num_threads > 0 ? num_threads : 1;
    g_target_uid = (uid_t)target_uid;
    g_show_progress = show_progress;
    atomic_store(&g_total_files, 0);
    atomic_store(&g_total_dirs, 0);
    atomic_store(&g_total_ignored, 0);
    atomic_store(&g_done, 0);

    queue_init(&g_queue, INITIAL_QUEUE_CAPACITY);
    queue_push(&g_queue, path);

    // If listing and dump_type includes directories, write the root directory entry
    if (g_list_mode && (g_dump_type == 1 || g_dump_type == 2 || g_dump_type == 3)) {
        int include_root = 1;
        if (is_path_ignored(path, path)) {
            include_root = 0;
        }
        if (include_root && g_target_uid != (uid_t)-1) {
            struct stat st;
            if (lstat(path, &st) == 0) {
                if (st.st_uid != g_target_uid) {
                    include_root = 0;
                }
            } else {
                include_root = 0;
            }
        }
        if (include_root) {
            pthread_mutex_lock(&g_out_lock);
            if (g_dump_type == 3) {
                write(g_out_fd, "D\t", 2);
            }
            write(g_out_fd, path, strlen(path));
            write(g_out_fd, "\n", 1);
            pthread_mutex_unlock(&g_out_lock);
        }
    }

    Py_BEGIN_ALLOW_THREADS

    pthread_t threads[g_num_threads];
    pthread_t prog_thread;

    if (g_show_progress) {
        pthread_create(&prog_thread, NULL, progress_thread, NULL);
    }

    for (int i = 0; i < g_num_threads; i++) {
        pthread_create(&threads[i], NULL, worker_thread, NULL);
    }

    for (int i = 0; i < g_num_threads; i++) {
        pthread_join(threads[i], NULL);
    }

    atomic_store(&g_done, 1);
    if (g_show_progress) {
        pthread_mutex_lock(&g_prog_lock);
        pthread_cond_signal(&g_prog_cond);
        pthread_mutex_unlock(&g_prog_lock);
        pthread_join(prog_thread, NULL);
    }

    Py_END_ALLOW_THREADS

    queue_free(&g_queue);

    if (close_fd_on_exit && g_out_fd >= 0) {
        close(g_out_fd);
        g_out_fd = -1;
    }

    free_ignore_patterns();

    long total_files = atomic_load(&g_total_files);
    long total_dirs = atomic_load(&g_total_dirs);
    long total_ignored = atomic_load(&g_total_ignored);
    long total_entries = total_files + total_dirs;

    PyObject* res_dict = PyDict_New();
    PyDict_SetItemString(res_dict, "files", PyLong_FromLong(total_files));
    PyDict_SetItemString(res_dict, "dirs", PyLong_FromLong(total_dirs));
    PyDict_SetItemString(res_dict, "total", PyLong_FromLong(total_entries));
    PyDict_SetItemString(res_dict, "ignored", PyLong_FromLong(total_ignored));

    return res_dict;
}

static PyMethodDef FastCountMethods[] = {
    {"count_files", (PyCFunction)py_count_files, METH_VARARGS | METH_KEYWORDS, "Parallel recursive file count and path dumper with wildcard ignore filters"},
    {NULL, NULL, 0, NULL}
};

static struct PyModuleDef fastcountmodule = {
    PyModuleDef_HEAD_INIT, "fastcount", NULL, -1, FastCountMethods
};

PyMODINIT_FUNC PyInit_fastcount(void) {
    return PyModule_Create(&fastcountmodule);
}
