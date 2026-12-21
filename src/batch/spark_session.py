"""Spark session for the batch jobs: local Spark + Delta Lake + S3A access to the OVHcloud bucket.

Configuration comes from the environment (.env on the data VM, written by deploy/scripts/push_env.sh):
    AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, AWS_DEFAULT_REGION (waw), S3_ENDPOINT, LAKE_BUCKET
Without LAKE_BUCKET (e.g. on a laptop) lake_path() points to the local folder data/lakehouse/.
"""
from __future__ import annotations

import os
from pathlib import Path

from delta import configure_spark_with_delta_pip
from pyspark.sql import SparkSession

ROOT = Path(__file__).resolve().parents[2]
HADOOP_AWS = "org.apache.hadoop:hadoop-aws:3.3.4"  # matches the Hadoop version bundled with Spark 3.5


def use_s3() -> bool:
    return bool(os.environ.get("LAKE_BUCKET"))


def lake_path(*parts: str) -> str:
    """Location in the lake: s3a://<bucket>/<parts...> on the VM, data/<parts...> locally."""
    if use_s3():
        return "s3a://" + "/".join([os.environ["LAKE_BUCKET"], *parts])
    return str(ROOT.joinpath("data", *parts))


def lake_format() -> str:
    """Table format of the lake: delta (default); parquet only for local tests without the Delta jars."""
    return os.environ.get("LAKE_FORMAT", "delta")


def get_spark(app: str, driver_memory: str = "3g") -> SparkSession:
    b = (SparkSession.builder.appName(app).master(os.environ.get("SPARK_MASTER", "local[*]"))
         .config("spark.driver.memory", os.environ.get("SPARK_DRIVER_MEMORY", driver_memory))
         .config("spark.sql.session.timeZone", "UTC")
         .config("spark.sql.shuffle.partitions", "8")       # small data: avoid 200 tiny tasks/files
         .config("spark.ui.showConsoleProgress", "false"))
    extra = []
    if use_s3():
        extra = [HADOOP_AWS]
        b = (b.config("spark.hadoop.fs.s3a.impl", "org.apache.hadoop.fs.s3a.S3AFileSystem")
             .config("spark.hadoop.fs.s3a.endpoint", os.environ["S3_ENDPOINT"])
             .config("spark.hadoop.fs.s3a.endpoint.region", os.environ.get("AWS_DEFAULT_REGION", "waw"))
             .config("spark.hadoop.fs.s3a.access.key", os.environ["AWS_ACCESS_KEY_ID"])
             .config("spark.hadoop.fs.s3a.secret.key", os.environ["AWS_SECRET_ACCESS_KEY"])
             .config("spark.hadoop.fs.s3a.path.style.access", "true")
             .config("spark.hadoop.fs.s3a.fast.upload", "true"))
    if lake_format() == "delta":
        b = (b.config("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension")
             .config("spark.sql.catalog.spark_catalog", "org.apache.spark.sql.delta.catalog.DeltaCatalog"))
        spark = configure_spark_with_delta_pip(b, extra_packages=extra).getOrCreate()
    else:  # LAKE_FORMAT=parquet: local tests without the Delta jars
        spark = b.getOrCreate()
    spark.sparkContext.setLogLevel("WARN")
    return spark
