"""Job payloads for the v2 queues. Same shape as the legacy ones plus `client_id`.

Unknown keys (client_id, gemId, tenderId, sender, ...) are ignored, so the routing
key never reaches business logic.
"""
from datetime import date
from typing import Annotated, Literal, Union

from pydantic import BaseModel, Field, TypeAdapter, model_validator


class FetchJob(BaseModel):
    type: Literal["GEM_DOWNLOAD", "RA_GEM_DOWNLOAD", "NON_GEM_DOWNLOAD"]
    referenceNo: str = Field(min_length=1)


class NicFetchJob(BaseModel):
    """{"type": "NIC_DOWNLOAD", "referenceNo": "<Tender ID>", "portal": "https://wbtenders.gov.in", "client_id": ...}"""
    type: Literal["NIC_DOWNLOAD"]
    referenceNo: str = Field(min_length=1)
    portal: str = Field(pattern=r"^https?://")


class FileParseJob(BaseModel):
    type: Literal["GEM_PDF_PARSING", "RA_GEM_PDF_PARSING", "NON_GEM_BOQ_PARSING"]
    referenceNo: str = Field(min_length=1)
    file_link: str = Field(min_length=1)


class CostingParseJob(BaseModel):
    type: Literal["COSTING_ATTACHMENT_PARSING"]
    referenceNo: str = Field(min_length=1)
    file_link: str | None = None
    file_type: Literal["network", "external"] | None = None
    decrypted_fileId: str | None = None


class SyncJob(BaseModel):
    """NIC scrape job from V2_SYNC_QUEUE: {"client_id": ..., "portals": ["https://etender.up.nic.in", ...], "days": 2}."""
    portals: list[Annotated[str, Field(pattern=r"^https?://")]] = Field(min_length=1)
    days: int = Field(default=0, ge=0)  # older days to include besides today; missing/0 = today only
    # A job that reaches split_minutes hands what is left to `parts` new jobs, so no search holds up the others.
    split_minutes: int | None = Field(default=None, ge=2, le=25)  # RabbitMQ takes a job back after 30 minutes
    parts: int = Field(default=3, ge=1, le=8)
    # Set on the jobs a split makes: one flow of one portal, and what of it is still to do.
    flow: Literal["keywords", "organisations"] | None = None
    keywords: list[tuple[str, str, str]] | None = None  # (category, sub-category, keyword)
    done: list[str] = []  # organisations already searched


class GemSyncJob(BaseModel):
    """GeM job from V2_GEM_QUEUE: the bids whose due date of submission is in this window, both days included."""
    closing_from: date
    closing_to: date
    split_minutes: int = Field(default=10, ge=2, le=25)
    parts: int = Field(default=2, ge=1, le=8)

    @model_validator(mode="after")
    def _in_order(self):
        if self.closing_to < self.closing_from:
            raise ValueError("closing_to is before closing_from")
        return self


class DocketJob(BaseModel):
    """Courier docket from V2_DOCKET_QUEUE: {"client_id": ..., "docketNo": "EY808951410IN", "serviceType": "India Post"}."""
    docketNo: str = Field(min_length=1)
    serviceType: str = Field(min_length=1)  # which courier; the trackers are listed in docket_track.TRACKERS


fetch_adapter = TypeAdapter(Annotated[Union[FetchJob, NicFetchJob], Field(discriminator="type")])
sync_adapter = TypeAdapter(SyncJob)
gem_sync_adapter = TypeAdapter(GemSyncJob)
docket_adapter = TypeAdapter(DocketJob)
parse_adapter = TypeAdapter(Annotated[Union[FileParseJob, CostingParseJob], Field(discriminator="type")])
