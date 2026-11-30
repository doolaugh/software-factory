"""Who may do what with the artifacts bucket, read from the two files that say so: the sandbox role's
policy in deploy/deploy.sh and the Lambda role and the bucket's lifecycle in deploy/factory.yaml.

Every project's sandbox runs with one role, so that role only ever writes to the bucket (`runs/` and the
dependency cache under `deps/`). What a sandbox needs back, the dispatcher Lambda signs a link for, and
may read exactly those names. A test with a fake bucket can't notice a read the role doesn't allow, so
these read the policies themselves. No AWS, and the files are read as text."""

import json
import re
from pathlib import Path

import pytest

DEPLOY = Path(__file__).parent.parent / "deploy"
BUCKET = "arn:aws:s3:::${FACTORY_BUCKET}"


def _list(value) -> list:
    return value if isinstance(value, list) else [value]


def sandbox_policy() -> dict:
    """The PERMISSION_POLICY heredoc of deploy.sh. Its ${VARIABLES} are all inside strings, so it is JSON as it stands."""
    script = (DEPLOY / "deploy.sh").read_text()
    body = script.split("PERMISSION_POLICY=$(cat <<JSON\n", 1)[1].split("\nJSON\n", 1)[0]
    return json.loads(body)


def section(text: str, name: str) -> str:
    """One top-level resource of the template (two spaces in), without its comments."""
    body = re.search(rf"^  {name}:\n(.*?)(?=^  \S|\Z)", text, re.M | re.S).group(1)
    return re.sub(r"^\s*#.*\n", "", body, flags=re.M)


def template() -> str:
    return (DEPLOY / "factory.yaml").read_text()


def test_the_sandbox_role_can_only_write_to_the_bucket_under_runs_and_deps():
    statements = sandbox_policy()["Statement"]
    assert all(s["Effect"] == "Allow" and "NotAction" not in s and "NotResource" not in s for s in statements)
    actions = [a for s in statements for a in _list(s["Action"])]
    assert not [a for a in actions if a == "*" or re.match(r"s3:(Get|List|\*)", a, re.I)]
    assert {a for a in actions if a.lower().startswith("s3:")} == {"s3:PutObject", "s3:AbortMultipartUpload"}

    # Each S3 action and where it applies: uploads to both prefixes, cleaning up a failed upload in deps/ only.
    allowed = {}
    for s in statements:
        for action in _list(s["Action"]):
            if action.startswith("s3:"):
                allowed.setdefault(action, set()).update(_list(s["Resource"]))
    assert allowed == {"s3:PutObject": {f"{BUCKET}/runs/*", f"{BUCKET}/deps/*"},
                       "s3:AbortMultipartUpload": {f"{BUCKET}/deps/*"}}
    # ...and nothing else in the policy names the bucket, or any other.
    named = {r for s in statements for r in _list(s["Resource"]) if r.startswith("arn:aws:s3")}
    assert named == {f"{BUCKET}/runs/*", f"{BUCKET}/deps/*"}


def test_the_lambda_role_reads_only_a_retrys_two_files_and_the_dependency_cache():
    role = section(template(), "OrchestratorRole")
    reads = [s for s in role.split("- Sid: ")[1:] if "s3:" in s]
    assert [s.split("\n", 1)[0] for s in reads] == ["UnfinishedWorkForRetries", "DependencyCacheLinks"]
    assert set(re.findall(r"\bs3:[\w*]+", role)) == {"s3:GetObject"}
    for statement in reads:
        assert "Effect: Allow" in statement
        # Every resource of the statement is a name in the artifacts bucket: no "*", no other bucket.
        resources = re.search(r"Resource:(.*?)(?=^\s*\w+:|\Z)", statement, re.M | re.S).group(1)
        assert len(re.findall(r"\$\{ArtifactsBucket\.Arn\}/", resources)) == len(re.findall(r"\S+.*", resources))
    assert sorted(re.findall(r"\$\{ArtifactsBucket\.Arn\}([^\"\s]*)", "".join(reads))) == [
        "/deps/*", "/runs/*/progress.md", "/runs/*/resume.patch"]

    # The only other S3 action in the template is the bucket policy's refusal of plain HTTP.
    text = re.sub(r"^\s*#.*\n", "", template(), flags=re.M)
    assert set(re.findall(r"\bs3:[\w*]+", text)) == {"s3:GetObject", "s3:*"}
    assert "s3:" not in section(text, "WebhookRole")
    denied = section(text, "ArtifactsBucketPolicy")
    assert "Effect: Deny" in denied and "Effect: Allow" not in denied and "s3:*" in denied


def test_everything_in_the_bucket_expires_and_an_upload_cut_short_leaves_nothing_behind():
    text = template()
    assert re.search(r"^  ArtifactRetentionDays:\n    Type: Number\n    Default: 30$", text, re.M)
    lifecycle = section(text, "ArtifactsBucket").split("LifecycleConfiguration:", 1)[1]
    rules = [r.split() for r in lifecycle.split("- Id: ")[1:]]
    # No Prefix on either rule: run artifacts and cache archives alike. An expired archive is a cache miss.
    assert rules == [
        ["expire-run-artifacts", "Status:", "Enabled", "ExpirationInDays:", "!Ref", "ArtifactRetentionDays"],
        ["abort-incomplete-uploads", "Status:", "Enabled", "AbortIncompleteMultipartUpload:", "{", "DaysAfterInitiation:", "1", "}"],
    ]


def test_the_template_is_still_well_formed_and_says_the_same_when_parsed():
    """The checks above slice text. This one loads the template, so a statement they would misread is caught."""
    yaml = pytest.importorskip("yaml")

    class Loader(yaml.SafeLoader):
        pass

    def tagged(loader, suffix, node):      # !Ref, !Sub, !GetAtt...: keep the value, the tag doesn't matter here
        if isinstance(node, yaml.ScalarNode):
            return loader.construct_scalar(node)
        return loader.construct_sequence(node, deep=True) if isinstance(node, yaml.SequenceNode) else loader.construct_mapping(node, deep=True)

    Loader.add_multi_constructor("!", tagged)
    parsed = yaml.load(template(), Loader=Loader)
    resources = parsed["Resources"]
    assert all(isinstance(r, dict) and r.get("Type", "").startswith("AWS::") for r in resources.values())
    assert parsed["Parameters"]["ArtifactRetentionDays"] == {"Type": "Number", "Default": 30}

    assert resources["ArtifactsBucket"]["Properties"]["LifecycleConfiguration"]["Rules"] == [
        {"Id": "expire-run-artifacts", "Status": "Enabled", "ExpirationInDays": "ArtifactRetentionDays"},
        {"Id": "abort-incomplete-uploads", "Status": "Enabled", "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 1}},
    ]

    s3 = {}
    for name, resource in resources.items():
        if resource["Type"] != "AWS::IAM::Role":
            continue
        for policy in resource["Properties"].get("Policies", []):
            for s in policy["PolicyDocument"]["Statement"]:
                if any(a == "*" or a.startswith("s3:") for a in _list(s["Action"])):
                    s3.setdefault(name, []).append((s["Effect"], _list(s["Action"]), _list(s["Resource"])))
    assert s3 == {"OrchestratorRole": [
        ("Allow", ["s3:GetObject"], ["${ArtifactsBucket.Arn}/runs/*/resume.patch", "${ArtifactsBucket.Arn}/runs/*/progress.md"]),
        ("Allow", ["s3:GetObject"], ["${ArtifactsBucket.Arn}/deps/*"]),
    ]}
