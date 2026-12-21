# Image for batch jobs and training on the data VM: Python + Java 17 + PySpark 3.5 + Delta Lake.
# libgomp1 = OpenMP runtime needed by LightGBM (and used by CatBoost).
# bookworm is pinned because it still ships OpenJDK 17 (Spark 3.5 runs on Java 8/11/17).
FROM python:3.11-slim-bookworm

RUN apt-get update \
 && apt-get install -y --no-install-recommends openjdk-17-jre-headless libgomp1 procps curl \
 && rm -rf /var/lib/apt/lists/*
ENV JAVA_HOME=/usr/lib/jvm/java-17-openjdk-amd64 \
    PYTHONUNBUFFERED=1

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
      "pyspark==3.5.3" "delta-spark==3.2.1" boto3 catboost scikit-learn "psycopg[binary]>=3.2"

WORKDIR /workspace
