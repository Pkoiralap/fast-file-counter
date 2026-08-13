from setuptools import setup, Extension

module = Extension(
    "fastcount",
    sources=["fastcount.c"],
    extra_compile_args=["-O3", "-pthread"],
    extra_link_args=["-pthread"]
)

setup(
    name="fastcount",
    version="1.0",
    ext_modules=[module],
)
