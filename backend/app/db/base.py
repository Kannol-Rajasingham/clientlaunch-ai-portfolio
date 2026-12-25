from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase

BUSINESS_SCHEMA = "clientlaunch"


class Base(DeclarativeBase):
    metadata = MetaData(
        schema=BUSINESS_SCHEMA,
        naming_convention={
            "pk": "pk_%(table_name)s",
            "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
        },
    )
