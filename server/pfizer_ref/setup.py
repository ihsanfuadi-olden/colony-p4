from setuptools import setup, find_packages

setup(
    name="pfizer-server",
    version="0.1.1",
    author="Michael Kaca",
    author_email="",
    description="Pfizer Server repo, forked from gsk repo",
    packages=find_packages(),
    license="",
    install_requires=[
        # Add any dependencies here, e.g., "paramiko>=3.0.0"
    ],
    python_requires=">=3.9.0",
)

