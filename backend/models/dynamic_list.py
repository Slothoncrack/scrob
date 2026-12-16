from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base


class DynamicListConfig(Base):
    """Filter definition that turns a plain List into a dynamic list.

    The list's items are materialized into ``list_items`` by
    ``core.dynamic_lists.refresh_dynamic_list`` - on demand and on the
    schedule given by ``refresh_interval_hours`` - so every existing list
    surface (web UI, Kodi/Trakt/MDBList sync, exports) keeps working
    unchanged. ``filters`` is the validated JSON form of
    ``core.dynamic_lists.DynamicFilters``.
    """

    __tablename__ = "dynamic_list_configs"

    id                     : Mapped[int]           = mapped_column(Integer, primary_key=True)
    list_id                : Mapped[int]           = mapped_column(ForeignKey("lists.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    filters                : Mapped[dict]          = mapped_column(JSONB, nullable=False)
    refresh_interval_hours : Mapped[int]           = mapped_column(Integer, nullable=False, default=24, server_default="24")
    enabled                : Mapped[bool]          = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    last_refreshed_at      : Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_error             : Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at             : Mapped[datetime]      = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at             : Mapped[datetime]      = mapped_column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)

    list : Mapped["List"] = relationship(back_populates="dynamic_config")
