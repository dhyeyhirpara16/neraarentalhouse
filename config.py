import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
INSTANCE_DIR = BASE_DIR / "instance"
INSTANCE_DIR.mkdir(parents=True, exist_ok=True)

DATA_DIR = Path(os.environ.get("NRH_DATA_DIR", str(INSTANCE_DIR)))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DEFAULT_DB_PATH = (DATA_DIR / "neraa_erp.db").as_posix()


class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY", "dev-secret-change-me")
    SQLALCHEMY_DATABASE_URI = os.environ.get(
        "DATABASE_URL", f"sqlite:///{DEFAULT_DB_PATH}"
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {"connect_args": {"timeout": 30}}
    COMPANY_NAME = "NERAA RENTAL HOUSE"
    COMPANY_TAGLINE = "Premium Clothing Rental Management"
    PRODUCT_UPLOAD_DIR = os.environ.get(
        "PRODUCT_UPLOAD_DIR", str(BASE_DIR / "app" / "static" / "uploads" / "products")
    )
