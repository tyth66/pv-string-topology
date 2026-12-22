from pv_service import errors


def test_error_categories_cover_boundary_failure_families():
    class ValidationError(Exception):
        pass

    class S3Error(Exception):
        pass

    class LeaseLost(Exception):
        pass

    class StorageIntegrityError(Exception):
        pass

    assert errors.error_category(ValidationError("bad")) == "validation"
    assert errors.error_category(S3Error("down")) == "external_service"
    assert errors.error_category(LeaseLost("expired")) == "concurrency"
    assert errors.error_category(StorageIntegrityError("digest")) == "storage"
    assert errors.error_category(TimeoutError("slow")) == "external_service"
    assert errors.error_category(RuntimeError("boom")) == "internal"
