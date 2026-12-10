from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.core.models import CandidateProfile, ExtractedDocument, StoredResume, WorkExperience
from app.services.candidate_upload_intake import (
    CandidateUploadError,
    UploadedDocument,
    intake_uploaded_candidate,
    route_embedded_identity_documents,
)


class MemoryRepository:
    def __init__(self):
        self.records = {}

    def find_by_resume_hash(self, _digest):
        return None

    def find_by_email_or_phone(self, _email, _phone):
        return None

    def find_by_passport_key(self, key):
        return next(
            (record for record in self.records.values() if record.passport_key == key),
            None,
        )

    def insert(self, record):
        self.records[record.id] = record
        return record.id

    def get(self, candidate_id):
        return self.records.get(candidate_id)

    def delete(self, candidate_id):
        return self.records.pop(candidate_id, None) is not None


class ParsedResume:
    def __init__(self, source="veris_ocr_api"):
        self.source = source

    def parse_file(self, _data, _filename):
        profile = CandidateProfile(
            is_resume=True,
            confidence=0.93,
            full_name="  Meera Nair  ",
            email=" meera@example.com ",
            phone=" +91 98765 43210 ",
            skills=["Wiring"],
            work_experience=[
                WorkExperience(company="Acme", designation="Electrician", provider_noise="drop me")
            ],
            additional_info={
                "extraction_source": self.source,
                "unwanted": "drop me",
                # Candidate facts Veris resolves but the profile schema has no
                # column for. These are what the profile screen shows as the
                # industry and highest-qualification rows.
                "industry": "Healthcare",
                "highest_qualification": " B.Sc. Nursing ",
            },
            raw_ocr={"pages": [{"text": "sensitive provider text"}]},
            provider_only_field="drop me",
        )
        return profile, ExtractedDocument(
            text="resume text",
            method="veris_resume_api",
            ocr_used=True,
            char_count=11,
        )


def upload(name, data=b"bytes", mime="application/pdf"):
    return UploadedDocument(data=data, filename=name, mime_type=mime)


def stored_resume(**_kwargs):
    return StoredResume(
        original_filename="meera.pdf",
        mime_type="application/pdf",
        size=12,
        sha256="resume-hash",
        storage_backend="local",
        storage_key="2026/08/meera.pdf",
    )


def test_combined_cv_routes_embedded_passport_to_its_endpoint():
    extracted = ExtractedDocument(
        text="cv\npassport",
        method="pdf_text",
        pages=[
            {"page_number": 1, "text": "candidate resume experience", "kind": "resume"},
            {"page_number": 2, "text": "Republic of India Passport P<IND", "kind": "id_document"},
        ],
        resume_pages=[1],
    )
    routed = SimpleNamespace(
        passes=[SimpleNamespace(mode="passport", status="succeeded")]
    )

    with patch("app.services.candidate_upload_intake.settings.veris_ocr_api_key", "key"), \
         patch("app.ingestion.multipass.MultipassExtractor.run", return_value=routed) as run:
        modes = route_embedded_identity_documents(
            upload("combined.pdf", b"pdf"),
            candidate_id="candidate-1",
            storage_key="resumes/combined.pdf",
            provider="crm_upload",
            account_id="staff-1",
            message_id="crm-upload/candidate-1",
            attachment_id="digest",
            extracted=extracted,
        )

    assert modes == ["passport"]
    assert run.call_args.args[0] == [
        "candidate resume experience",
        "Republic of India Passport P<IND",
    ]
    assert run.call_args.kwargs["candidate_id"] == "candidate-1"


def test_manual_intake_creates_candidate_with_preferences_and_no_resume_or_ocr_key():
    repository = MemoryRepository()

    with patch("app.services.candidate_upload_intake.settings.veris_ocr_api_key", ""):
        result = intake_uploaded_candidate(
            resume=None,
            repository=repository,
            uploader_id="admin-1",
            full_name=" Meera Nair ",
            email=" meera@example.com ",
            job_id="electrician",
            job_title="Electrician",
            destination_countries=["UAE", " Qatar "],
        )

    candidate = result.candidate
    assert candidate.source == "whatsapp"
    assert candidate.resume is None
    assert candidate.resume_hash is None
    assert candidate.cv_required is False
    assert candidate.profile.full_name == "Meera Nair"
    assert candidate.profile.job_id == "electrician"
    assert candidate.profile.job_title == "Electrician"
    assert candidate.profile.job_preference == "Electrician"
    # Every country the recruiter picked is kept, and the first is the one the
    # CV policy and the balancer read.
    assert candidate.profile.destination_countries == ["UAE", "Qatar"]
    assert candidate.profile.destination_country == "UAE"


def test_manual_intake_allows_an_empty_placeholder_candidate():
    repository = MemoryRepository()

    with patch("app.services.candidate_upload_intake.settings.veris_ocr_api_key", ""):
        result = intake_uploaded_candidate(
            resume=None,
            repository=repository,
            uploader_id="staff-1",
        )

    candidate = result.candidate
    assert candidate.source == "whatsapp"
    assert candidate.profile.full_name is None
    assert candidate.profile.email is None
    assert candidate.profile.phone is None
    assert candidate.email_key is None
    assert candidate.phone_key is None
    assert candidate.status == "needs_review"
    assert repository.get(candidate.id) == candidate


def test_manually_adding_a_deleted_candidate_is_an_intentional_recreation():
    class DeletedRepository(MemoryRepository):
        def was_deleted(self, **_signals):
            return True

    repository = DeletedRepository()
    with patch("app.services.candidate_upload_intake.settings.veris_ocr_api_key", ""):
        result = intake_uploaded_candidate(
            resume=None,
            repository=repository,
            uploader_id="staff-1",
            full_name="Meera Nair",
            email="meera@example.com",
            phone="+91 98765 43210",
        )

    assert result.candidate.id in repository.records
    assert result.candidate.profile.email == "meera@example.com"


def test_upload_intake_routes_each_identity_file_to_veris_and_keeps_only_declared_profile_fields():
    repository = MemoryRepository()
    aadhaar_result = {
        "aadhaar": {
            "name": "Meera Nair",
            "aadhaar_number": "123412349017",
            "masked_aadhaar_number": "XXXXXXXX9017",
            "aadhaar_number_valid": True,
            "address": "Kochi",
        },
        "provider_debug": "not public",
    }
    passport_result = {
        "mrz": {
            "passport_number": "Z1234567",
            "surname": "NAIR",
            "given_names": "MEERA",
            "expiry_date": "2034-05-01",
            "all_check_digits_valid": True,
        },
        "confidence": 0.99,
        "raw_mrz": "not public",
    }

    def run_job(_data, _filename, mode, _key, **_kwargs):
        if _filename == "passport-address.jpg":
            result = {"fields": {"address": "Kochi"}, "confidence": 0.91}
        else:
            result = aadhaar_result if mode == "aadhaar" else passport_result
        return SimpleNamespace(job_id=f"job-{mode}"), SimpleNamespace(
            succeeded=True,
            timed_out=False,
            job_id=f"job-{mode}",
            result=result,
        )

    with patch("app.services.candidate_upload_intake.settings.veris_ocr_api_key", "test-key"), \
         patch("app.services.candidate_upload_intake.ocr_gateway.run_job", side_effect=run_job) as gateway, \
         patch("app.services.candidate_upload_intake.store_resume", side_effect=stored_resume), \
         patch("app.services.candidate_upload_intake.identity_files.store", return_value={"storage_key": "id/file"}), \
         patch("app.services.candidate_upload_intake.identity_records.store_aadhaar_record") as store_aadhaar, \
         patch("app.services.candidate_upload_intake.identity_records.store_passport_record") as store_passport:
        result = intake_uploaded_candidate(
            resume=upload("meera.pdf", b"resume"),
            aadhaar=[
                upload("aadhaar-front.jpg", b"aadhaar-front", "image/jpeg"),
                upload("aadhaar-back.jpg", b"aadhaar-back", "image/jpeg"),
            ],
            passport=[
                upload("passport-address.jpg", b"passport-address", "image/jpeg"),
                upload("passport-data.jpg", b"passport-data", "image/jpeg"),
            ],
            repository=repository,
            uploader_id="admin-1",
            parser=ParsedResume(),
        )

    assert [call.args[2] for call in gateway.call_args_list] == [
        "aadhaar", "aadhaar", "passport", "passport",
    ]
    assert result.candidate.profile.full_name == "Meera Nair"
    assert result.candidate.profile.raw_ocr is None
    # Curation drops the provider and audit payload and keeps the candidate's
    # own facts. Emptying the dict wholesale lost the qualification Veris had
    # read, and the profile screen fell back to guessing one from the education
    # list — reporting a Class 10 certificate for a B.Sc. Nursing candidate.
    assert result.candidate.profile.additional_info == {
        "industry": "Healthcare",
        "highest_qualification": "B.Sc. Nursing",
    }
    assert "provider_only_field" not in (result.candidate.profile.model_extra or {})
    assert "provider_noise" not in (result.candidate.profile.work_experience[0].model_extra or {})
    assert result.candidate.profile.passport_number == "Z1234567"
    assert result.candidate.passport_key == "Z1234567"
    assert result.candidate.resume.ocr_used is True
    assert result.candidate.cv_required is True

    assert set(result.identity) == {"aadhaar", "passport"}
    assert len(result.identity["aadhaar"]) == 2
    assert len(result.identity["passport"]) == 2
    assert result.identity["passport"][0]["printed_fields"] == {"address": "Kochi"}
    assert "provider_debug" not in result.identity["aadhaar"][0]
    assert "aadhaar_number" not in result.identity["aadhaar"][0]
    assert "vid" not in result.identity["aadhaar"][0]
    assert result.identity["aadhaar"][0]["masked_aadhaar_number"] == "XXXXXXXX9017"
    assert "raw_mrz" not in result.identity["passport"][1]
    assert result.identity["passport"][1]["check_digits_valid"] is True
    assert store_aadhaar.call_args.kwargs["provider"] == "manual_upload"
    assert store_passport.call_args.kwargs["account_id"] == "admin-1"
    assert store_aadhaar.call_count == 2
    assert store_passport.call_count == 2


def test_upload_intake_refuses_resume_parser_fallback_instead_of_saving_lower_quality_data():
    repository = MemoryRepository()
    with patch("app.services.candidate_upload_intake.settings.veris_ocr_api_key", "test-key"):
        with pytest.raises(CandidateUploadError) as raised:
            intake_uploaded_candidate(
                resume=upload("meera.pdf", b"resume"),
                repository=repository,
                uploader_id="admin-1",
                parser=ParsedResume(source="heuristic_fallback"),
            )

    assert raised.value.code == "resume_veris_failed"
    assert raised.value.status_code == 502
    assert repository.records == {}


def test_upload_intake_rejects_failed_passport_checksum_before_creating_candidate():
    repository = MemoryRepository()
    outcome = SimpleNamespace(
        succeeded=True,
        timed_out=False,
        job_id="job-passport",
        result={
            "mrz": {
                "passport_number": "Z1234567",
                "all_check_digits_valid": False,
            }
        },
    )
    with patch("app.services.candidate_upload_intake.settings.veris_ocr_api_key", "test-key"), \
         patch("app.services.candidate_upload_intake.ocr_gateway.run_job", return_value=(None, outcome)):
        with pytest.raises(CandidateUploadError) as raised:
            intake_uploaded_candidate(
                resume=upload("meera.pdf", b"resume"),
                passport=upload("passport.jpg", b"passport", "image/jpeg"),
                repository=repository,
                uploader_id="admin-1",
                parser=ParsedResume(),
            )

    assert raised.value.code == "invalid_passport_mrz"
    assert repository.records == {}


def test_upload_intake_accepts_a_passport_read_from_the_printed_page():
    """VeriIS's printed-page read is "not checked", not "checksum failed".

    With no usable MRZ band (a flatbed scan of the whole booklet, say) VeriIS
    reads the data page instead and reports `all_check_digits_valid: false`
    because that read has no check digits. Refusing it turned away passports
    whose MRZ is perfectly valid.
    """
    repository = MemoryRepository()
    outcome = SimpleNamespace(
        succeeded=True,
        timed_out=False,
        job_id="job-passport",
        result={
            "mrz_source": "visual",
            "mrz": {
                "passport_number": "T2752884",
                "surname": "ARUMUGAM",
                "given_names": "KARTHICK",
                "all_check_digits_valid": False,
            },
        },
    )
    with patch("app.services.candidate_upload_intake.settings.veris_ocr_api_key", "test-key"),          patch("app.services.candidate_upload_intake.ocr_gateway.run_job", return_value=(None, outcome)),          patch("app.services.candidate_upload_intake.identity_files.store", return_value={"storage_key": "id/file"}),          patch("app.services.candidate_upload_intake.identity_records.store_passport_record"):
        result = intake_uploaded_candidate(
            resume=None,
            passport=upload("passport.pdf", b"passport", "application/pdf"),
            repository=repository,
            uploader_id="admin-1",
            full_name="Karthick",
        )

    assert result.candidate.passport_key == "T2752884"
    assert result.identity["passport"][0]["check_digits_valid"] is None
    assert result.identity["passport"][0]["mrz_source"] == "visual"


def test_passport_record_from_the_printed_page_is_unchecked_and_does_not_rename():
    from app.db.identity_records import check_digits_verdict, passport_name

    visual = {"mrz_source": "visual", "mrz": {"all_check_digits_valid": False}}
    assert check_digits_verdict(visual) is None
    assert check_digits_verdict({"mrz_source": "mrz", "mrz": {"all_check_digits_valid": False}}) is False
    assert check_digits_verdict({"mrz": {"all_check_digits_valid": True}}) is True
    assert passport_name({"given_names": "KARTHICK", "surname": "ARUMUGAM", "mrz_source": "visual"}) == ""


def test_upload_intake_rejects_a_passport_already_owned_by_another_candidate():
    repository = MemoryRepository()
    outcome = SimpleNamespace(
        succeeded=True,
        timed_out=False,
        job_id="job-passport",
        result={
            "mrz": {
                "passport_number": "z 1234-567",
                "all_check_digits_valid": True,
            }
        },
    )
    with patch("app.services.candidate_upload_intake.settings.veris_ocr_api_key", "test-key"), \
         patch("app.services.candidate_upload_intake.ocr_gateway.run_job", return_value=(None, outcome)), \
         patch("app.services.candidate_upload_intake.identity_files.store", return_value={"storage_key": "id/file"}), \
         patch("app.services.candidate_upload_intake.identity_records.store_passport_record"):
        first = intake_uploaded_candidate(
            resume=None,
            passport=upload("passport-one.jpg", b"passport-one", "image/jpeg"),
            repository=repository,
            uploader_id="admin-1",
            full_name="First Registration",
        )

        with pytest.raises(CandidateUploadError) as raised:
            intake_uploaded_candidate(
                resume=None,
                passport=upload("passport-two.jpg", b"passport-two", "image/jpeg"),
                repository=repository,
                uploader_id="admin-1",
                full_name="Second Registration",
                email="different@example.com",
                phone="+60123456789",
            )

    assert raised.value.status_code == 409
    assert raised.value.code == "duplicate_passport"
    assert len(repository.records) == 1
    assert next(iter(repository.records)) == first.candidate.id


def test_upload_intake_rolls_back_candidate_and_files_when_identity_filing_fails():
    repository = MemoryRepository()
    outcome = SimpleNamespace(
        succeeded=True,
        timed_out=False,
        job_id="job-passport",
        result={
            "mrz": {
                "passport_number": "Z1234567",
                "all_check_digits_valid": True,
            }
        },
    )
    backend = MagicMock()
    with patch("app.services.candidate_upload_intake.settings.veris_ocr_api_key", "test-key"), \
         patch("app.services.candidate_upload_intake.ocr_gateway.run_job", return_value=(None, outcome)), \
         patch("app.services.candidate_upload_intake.store_resume", side_effect=stored_resume), \
         patch(
             "app.services.candidate_upload_intake.identity_files.store",
             return_value={"storage_backend": "local", "storage_key": "identity/passport.jpg"},
         ), \
         patch(
             "app.services.candidate_upload_intake.identity_records.store_passport_record",
             side_effect=RuntimeError("identity database unavailable"),
         ), \
         patch("app.services.candidate_upload_intake.identity_records.delete_for_candidate") as delete_identity, \
         patch("app.services.candidate_upload_intake.get_storage_backend", return_value=backend):
        with pytest.raises(CandidateUploadError) as raised:
            intake_uploaded_candidate(
                resume=upload("meera.pdf", b"resume"),
                passport=upload("passport.jpg", b"passport", "image/jpeg"),
                repository=repository,
                uploader_id="admin-1",
                parser=ParsedResume(),
            )

    assert raised.value.code == "document_storage_failed"
    assert repository.records == {}
    delete_identity.assert_called_once()
    assert {call.args[0] for call in backend.delete.call_args_list} == {
        "identity/passport.jpg",
        "2026/08/meera.pdf",
    }


class RefusesOnNationality:
    """A parser that refuses the way `parse_file` now does, before Veris."""

    def parse_file(self, _data, _filename):
        from app.core.exceptions import ForeignNationalityError

        raise ForeignNationalityError(
            "Attachment 'usman.pdf' was not ingested: rejected: other "
            "nationality (Pakistan) [confidence 0.99]"
        )


def test_a_hand_uploaded_foreign_cv_is_refused_as_policy_not_as_a_broken_scan():
    """One policy, both gates.

    The email path has always refused these; the upload path did not check at
    all, so a CV the desk cannot place got in by being uploaded rather than
    emailed. It must also not surface as `resume_ocr_failed`: a 502 blaming
    VeriIS for a document it read perfectly well sends a recruiter off to
    re-scan something that was never unreadable.
    """
    repository = MemoryRepository()
    with patch("app.services.candidate_upload_intake.settings.veris_ocr_api_key", "test-key"):
        with pytest.raises(CandidateUploadError) as raised:
            intake_uploaded_candidate(
                resume=upload("usman.pdf", b"resume"),
                repository=repository,
                uploader_id="admin-1",
                parser=RefusesOnNationality(),
            )

    assert raised.value.code == "foreign_nationality"
    assert raised.value.code != "resume_ocr_failed"
    assert "Pakistan" in str(raised.value)
    assert repository.records == {}, "a refused CV must not reach the database"
