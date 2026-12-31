from setuptools import find_packages, setup

setup(
    name="aegisrite-service",
    version="0.1.0",
    description="Aegis Autonomous Remediation & Fix Coordination Service",
    author="RITE Team",
    packages=find_packages(),
    python_requires=">=3.11",
    install_requires=[
        "fastapi>=0.110.0,<1.0.0",
        "uvicorn[standard]>=0.28.0,<1.0.0",
        "pydantic>=2.6.0,<3.0.0",
        "pydantic-settings>=2.2.0,<3.0.0",
        "sqlalchemy[asyncio]>=2.0.28,<3.0.0",
        "greenlet>=3.0.3,<4.0.0",
        "asyncpg>=0.29.0,<1.0.0",
        "alembic>=1.13.1,<2.0.0",
        "aiokafka>=0.10.0,<1.0.0",
        "pyjwt[crypto]>=2.10.1,<3.0.0",
        "passlib[bcrypt]>=1.7.4,<2.0.0",
        "httpx>=0.27.0,<1.0.0",
        "structlog>=24.1.0,<25.0.0",
    ],
    extras_require={
        "dev": [
            "pytest>=9.0.3,<10.0.0",
            "pytest-asyncio>=1.0.0,<2.0.0",
            "ruff>=0.3.0,<1.0.0",
            "mypy>=1.9.0,<2.0.0",
            "types-passlib>=1.7.7.20240327",
        ]
    },
)
