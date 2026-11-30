from pathlib import Path

GCP_TF = Path(__file__).resolve().parent.parent / "infrastructure" / "terraform-gcp"


def test_nothing_is_made_public():
    for path in GCP_TF.rglob("*.tf*"):
        if ".terraform" in path.parts:
            continue
        text = path.read_text()
        assert "allUsers" not in text and "allAuthenticatedUsers" not in text, path
