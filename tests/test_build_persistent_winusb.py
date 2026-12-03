import hashlib

import pytest

from tools.winspec import build_persistent_winusb as builder


def test_relocated_baseline_source_is_still_hash_checked(tmp_path):
    baseline = tmp_path / "private uploaded baseline"
    source = baseline / "winusb_acquisition" / "frame.c"
    source.parent.mkdir(parents=True)
    original = b"/* frozen source */\n"
    source.write_bytes(original)
    recorded = r"D:\Old Worktree\tools\winspec\USB_COMPAT\winusb_acquisition\frame.c"

    mapped = builder.remap_baseline_source(recorded, baseline.resolve())

    assert mapped == source.resolve()
    expected = hashlib.sha256(original).hexdigest()
    builder.verify_hash(mapped, expected)
    source.write_bytes(b"/* modified source */\n")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        builder.verify_hash(mapped, expected)


def test_relocated_source_rejects_parent_traversal(tmp_path):
    with pytest.raises(ValueError, match="Invalid baseline source path"):
        builder.remap_baseline_source(r"D:\old\usb_compat\..\outside.c", tmp_path.resolve())


def test_temperature_requires_portable_and_an_independent_output_directory(tmp_path):
    baseline = tmp_path / "private"
    requested = baseline / "candidate"
    with pytest.raises(ValueError, match="--temperature requires --portable"):
        builder.build(baseline, requested, temperature=True)
    with pytest.raises(ValueError, match="Build output must be outside"):
        builder.build(baseline, requested, portable=True, temperature=True)
    assert not baseline.exists()


def test_microsecond_build_explicitly_requires_portable_temperature_and_excludes_v8(tmp_path):
    baseline = tmp_path / "private"
    candidate = tmp_path / "candidate"
    with pytest.raises(ValueError, match="--microsecond-exposure requires --portable and --temperature"):
        builder.build(baseline, candidate, portable=True, microsecond_exposure=True)
    with pytest.raises(ValueError, match="Choose one exposure protocol"):
        builder.build(baseline, candidate, portable=True, temperature=True,
                      long_exposure=True, microsecond_exposure=True)
    assert not baseline.exists() and not candidate.exists()
