"""Values the detectors find are masked in output names, not only in contents."""

from lib import output_paths, pii


def test_detected_values_are_masked_in_file_and_folder_names(tmp_path):
    inp, out = tmp_path / "in", tmp_path / "out"
    files = [
        inp / "jane@example.com" / "123-45-6789.pdf",
        inp / "jane@example.com" / "987-65-4320.pdf",
        inp / "bob@example.com" / "notes.pdf",
    ]
    outputs = output_paths.plan_outputs(files, inp, out, [], (pii.EMAIL, pii.SSN))
    names = [p.relative_to(out).as_posix() for p in outputs.values()]

    assert len(set(names)) == 3
    for name in names:
        assert not pii.find_pii(name, (pii.EMAIL, pii.SSN))
        assert "example.com" not in name and "6789" not in name and "4320" not in name


def test_names_are_kept_when_the_detector_is_off(tmp_path):
    inp, out = tmp_path / "in", tmp_path / "out"
    source = inp / "123-45-6789.pdf"
    outputs = output_paths.plan_outputs([source], inp, out, ["x"], (pii.EMAIL,))

    assert outputs[source] == out / "123-45-6789_redacted.pdf"
