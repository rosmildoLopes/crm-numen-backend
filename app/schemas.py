from datetime import datetime, timezone, date
from decimal import Decimal
from typing import Annotated, Literal
from pydantic import BeforeValidator, StringConstraints, BaseModel, ConfigDict, EmailStr, Field, model_validator, field_serializer, field_validator, model_serializer

RequiredName=Annotated[str,StringConstraints(strip_whitespace=True,min_length=1,max_length=120)]
RequiredTitle=Annotated[str,StringConstraints(strip_whitespace=True,min_length=1,max_length=255)]
CurrencyCode=Annotated[str,BeforeValidator(lambda v:v.strip().upper() if isinstance(v,str) else v),StringConstraints(pattern=r'^[A-Z]{3}$')]

class ORM(BaseModel):
    model_config=ConfigDict(from_attributes=True)
    @field_serializer('*',when_used='json')
    def serialize_utc(self,value):
        if isinstance(value,datetime):
            return (value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)).isoformat()
        return value
class Login(BaseModel):
    # Login identifiers also support the legacy local administrator address.
    email: str=Field(min_length=3,max_length=255)
    password: str
    @field_validator('email')
    @classmethod
    def normalize_identifier(cls,value):return value.strip()
class Token(BaseModel): access_token: str; token_type: str='bearer'
class UserCreate(BaseModel): email: EmailStr; full_name: RequiredTitle; password: Annotated[str,Field(min_length=12,max_length=1024),BeforeValidator(lambda v:v if not isinstance(v,str) or v.strip() else '')]; role: str='vendedor'
class UserOut(ORM): id: int; email: str; full_name: str; role: str; active: bool
class UserUpdate(BaseModel): full_name: RequiredTitle|None=None; role: str|None=None; active: bool|None=None
class CourseCreate(BaseModel): name: RequiredTitle; description: str=''; price: Decimal=Field(default=Decimal('0'),ge=0); currency: CurrencyCode='ARS'; campus_course_id: str|None=None; price_on_request: bool=False
class CourseOut(ORM):
    id: int; name: str; description: str; price: Decimal|None; currency: str; active: bool; campus_course_id: str|None
    price_on_request: bool=False
    school_short_name: str=''
    school: str=''
    program_type: str=''
    duration: str=''
    @model_serializer(mode='wrap')
    def hide_unquoted_price(self,handler):
        result=handler(self)
        if self.price_on_request:result['price']=None
        return result
class LeadCreate(BaseModel): first_name: RequiredName; last_name: str=Field(default='',max_length=120); email: EmailStr; phone: str=Field(default='',max_length=50); source: str=Field(default='manual',max_length=80); course_id: int|None=None
class LeadUpdate(BaseModel): first_name: RequiredName|None=None; last_name: str|None=Field(default=None,max_length=120); email: EmailStr|None=None; phone: str|None=Field(default=None,max_length=50); source: str|None=Field(default=None,max_length=80); status: str|None=None; course_id: int|None=None; assigned_to_id: int|None=None
class LeadOut(ORM): id: int; first_name: str; last_name: str; email: str; phone: str; source: str; status: str; course_id: int|None; assigned_to_id: int|None; created_at: datetime
class NoteCreate(BaseModel): text: Annotated[str,StringConstraints(strip_whitespace=True,min_length=1,max_length=10000)]
class NoteOut(ORM): id: int; lead_id: int; author_id: int; text: str; created_at: datetime
class ActivityOut(ORM): id: int; lead_id: int; actor_id: int|None; action: str; detail: str; created_at: datetime
class SaleDetailsInput(BaseModel):
    document_number: Annotated[str,StringConstraints(strip_whitespace=True,min_length=1,max_length=30)]|None=None
    enrollment_email: EmailStr|None=None
    has_registration_fee: bool|None=None
    registration_fee: Decimal|None=Field(default=None,ge=0,max_digits=12,decimal_places=2)
    payment_method: Literal['debit','credit','transfer']|None=None
    installments: Literal[3,6,12]|None=None
    cohort_id: int|None=Field(default=None,gt=0)
    enrolled_on: date|None=None
    @model_validator(mode='after')
    def coherent(self):
        if self.has_registration_fee is True and self.registration_fee is None:raise ValueError('Indicar el importe de matrícula')
        if self.has_registration_fee is not True and self.registration_fee not in {None,Decimal('0')}:raise ValueError('El importe de matrícula requiere indicar que corresponde matrícula')
        if self.payment_method=='credit' and self.installments is None:raise ValueError('Indicar 3, 6 o 12 cuotas para crédito')
        if self.payment_method!='credit' and self.installments is not None:raise ValueError('Las cuotas corresponden únicamente a crédito')
        return self

class SaleDetailsOut(ORM):
    document_number: str|None
    enrollment_email: str|None
    has_registration_fee: bool|None
    registration_fee: Decimal|None
    payment_method: str|None
    installments: int|None
    cohort_id: int|None
    cohort_name: str
    enrolled_on: date|None

class SaleCreate(BaseModel):
    lead_id: int
    course_id: int
    amount: Decimal=Field(gt=0,max_digits=12,decimal_places=2)
    payment_reference: RequiredTitle
    details: SaleDetailsInput|None=None
    @model_validator(mode='after')
    def fee_within_total(self):
        if self.details and self.details.registration_fee is not None and self.details.registration_fee>self.amount:raise ValueError('La matrícula no puede superar el importe total registrado')
        return self
class CampusVerificationOut(ORM):
    status: str
    attempts: int
    error: str
    course_title: str
    campus_cohort_id: int|None
    campus_cohort_name: str
    verified_at: datetime|None
    next_attempt_at: datetime

class CampusEnrollmentOut(ORM):
    status: str
    email: str
    campus_course_id: int|None
    attempts: int
    error: str
    campus_user_id: int|None
    campus_enrollment_id: int|None
    student_created: bool
    synced_at: datetime|None
    next_attempt_at: datetime
    verification: CampusVerificationOut|None=None

class SaleOut(ORM):
    currency: str
    id: int
    lead_id: int
    course_id: int
    amount: Decimal
    payment_reference: str
    status: str
    details: SaleDetailsOut|None=None
    campus_enrollment: CampusEnrollmentOut|None=None
class PaymentConfirm(BaseModel): reference: RequiredTitle

class CourseUpdate(BaseModel):
    price_on_request: bool|None=None
    name: RequiredTitle|None=None
    description: str|None=None
    price: Decimal|None=Field(default=None,ge=0)
    currency: CurrencyCode|None=None
    active: bool|None=None
    campus_course_id: str|None=None
