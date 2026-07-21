from setuptools import setup, find_packages

setup(
    name='sonic-clockcfgd',
    version='1.0.0',
    description='SONiC PTP configuration daemon (clockcfgd)',
    license='Apache 2.0',
    author='SONiC Team',
    url='https://github.com/sonic-net/sonic-clock',
    packages=find_packages(exclude=['tests', 'tests.*']),
    install_requires=[
        'Jinja2>=2.10',
    ],
    setup_requires=[
        'wheel',
    ],
    tests_require=[
        'pytest',
    ],
    extras_require={
        'testing': [
            'pytest',
        ],
    },
    classifiers=[
        'Intended Audience :: Developers',
        'Operating System :: POSIX :: Linux',
        'Programming Language :: Python :: 3',
    ],
)
