from typing import Literal
from pydantic import BaseModel, Field

MinistryCategory = Literal[
    "Helyi Önkormányzat",
    "Nemzetgazdasági Minisztérium (NGM)",
    "Belügyminisztérium (BM)",
    "Energiaügyi Minisztérium (EM)",
    "Építési és Közlekedési Minisztérium (ÉKM)",
    "Agrárminisztérium (AM)",
    "Igazságügyi Minisztérium (IM)",
    "Kulturális és Innovációs Minisztérium (KIM)",
    "Külgazdasági és Külügyminisztérium (KKM)",
    "Közigazgatási és Területfejlesztési Minisztérium (KTM)",
    "Honvédelmi Minisztérium (HM)",
    "Európai Uniós Ügyek Minisztériuma (EÜM)",
    "Alkotmánybíróság (AB)",
    "Miniszterelnökség / Egyéb",
]

class CollectorOutput(BaseModel):
    document_id: str = Field(description="Egyedi azonosító vagy iktatószám")
    source_level: Literal["LOCAL", "HUNGARY", "EU"]
    is_relevant: bool = Field(description="True, ha normatív szabályozás, tervezet vagy tételes testületi napirend")
    exclusion_reason: str | None = Field(default=None)
    title: str
    source_url: str
    published_date: str | None = Field(default=None, description="YYYY-MM-DD")
    effective_date: str | None = Field(default=None, description="YYYY-MM-DD")
    consultation_deadline: str | None = Field(default=None, description="YYYY-MM-DD")
    cleaned_text: str

class ClassifierOutput(BaseModel):
    document_id: str
    source_level: Literal["LOCAL", "HUNGARY", "EU"]
    ministry_category: MinistryCategory
    document_type: Literal[
        "Törvény", "Kormányrendelet", "Miniszteri rendelet",
        "Önkormányzati rendelet", "EU-rendelet", "EU-irányelv",
        "Jogszabálytervezet", "Előterjesztés", "EU COM-javaslat",
    ]
    status: Literal["TERVEZET_EGYEZTETES", "TORVENYJAVASLAT", "KIHIRDETVE", "HATALYBA_LEPETT", "LEZAJLOTT"]
    impact_level: Literal["MAGAS", "KOZEPES", "ALACSONY"]
    tags: list[str] = Field(min_length=2, max_length=4)

class LegalAnalystOutput(BaseModel):
    document_id: str
    short_title: str
    summary: str
    key_changes: list[str] = Field(min_length=1, max_length=3)
    affected_parties: list[str]
    effective_note: str
