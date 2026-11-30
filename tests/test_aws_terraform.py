"""Static checks on the AWS Terraform (no AWS account needed). `terraform validate` runs in CI."""
import json
import re
from pathlib import Path

from scripts.validate_iam_policies import POLICIES, render

AWS_TF = Path(__file__).resolve().parent.parent / "infrastructure" / "terraform"
TF = "\n".join(p.read_text() for p in AWS_TF.glob("*.tf"))


def test_every_policy_template_is_used_by_terraform():
    used = set(re.findall(r'policies/([\w.-]+\.json\.tftpl)', TF))
    assert used == set(POLICIES)


def test_no_policy_allows_everyone():
    for name in POLICIES:
        for stmt in json.loads(render(name))["Statement"]:
            if stmt["Effect"] == "Allow":
                assert stmt.get("Principal") != "*" and stmt.get("Principal") != {"AWS": "*"}, (name, stmt["Sid"])


def test_lake_is_encrypted_private_and_tls_only():
    assert 'sse_algorithm     = "aws:kms"' in TF
    assert TF.count("restrict_public_buckets = true") == 2  # lake and audit buckets
    assert "aws:SecureTransport" in render("lake-bucket.json.tftpl")


def test_only_gold_is_catalogued_for_athena():
    locations = re.findall(r'(?<!_)location\s+=\s+"s3://\$\{aws_s3_bucket\.lake\.bucket\}/([\w-]+)/', TF)
    assert locations and set(locations) == {"gold"}
