"""命令行工具：manifest 生成、check 只读校验与 claims 输出。"""

from __future__ import annotations

import json

from funcpatch import PatchManifest, PatchUnit, validate_manifest
from funcpatch.cli import main
from tests.harness import GitRepo


def _sample_repo(lab) -> GitRepo:
    repo = GitRepo(lab.root / "cli_repo")
    base = "def compute(x):\n    return x + 1\n"
    head = "def compute(x):\n    return x * 3\n"
    repo.write("cli_lib.py", base)
    repo.commit("base")
    repo.write("cli_lib.py", head)
    repo.commit("head")
    return repo


def test_cli_generates_checks_and_reports_claims(lab, tmp_path, capsys):
    repo = _sample_repo(lab)
    lab.write("cli_lib", "def compute(x):\n    return x + 1\n")
    module = lab.load("cli_lib")
    output = tmp_path / "build" / "manifest.json"

    assert (
        main(
            [
                "manifest",
                "--repo",
                str(repo.path),
                "--base",
                "HEAD~1",
                "--head",
                "HEAD",
                "--owner",
                "cli-owner",
                "--out",
                str(output),
            ]
        )
        == 0
    )
    assert "单元 1 个" in capsys.readouterr().out
    data = json.loads(output.read_text(encoding="utf-8"))
    assert data["owner"] == "cli-owner"
    assert data["units"][0]["target"] == "cli_lib:compute"

    assert main(["check", "--manifest", str(output), "--owner", "cli-owner"]) == 0
    assert "清单可应用" in capsys.readouterr().out
    assert module.compute(2) == 3

    assert main(["check", "--manifest", str(output), "--owner", "other"]) == 1
    assert "owner 未命中" in capsys.readouterr().err

    assert main(["claims"]) == 0
    assert json.loads(capsys.readouterr().out) == {}

    lab.write("cli_lib", "def compute(x):\n    return x + 99\n")
    lab.load("cli_lib")
    assert main(["check", "--manifest", str(output), "--owner", "cli-owner"]) == 1
    assert "基线漂移" in capsys.readouterr().err


def test_cli_error_exit_codes(lab, tmp_path, capsys):
    assert (
        main(
            [
                "manifest",
                "--repo",
                str(tmp_path / "not_git"),
                "--base",
                "HEAD~1",
                "--head",
                "HEAD",
                "--owner",
                "o",
                "--out",
                str(tmp_path / "out.json"),
            ]
        )
        == 2
    )
    assert "git " in capsys.readouterr().err

    assert main(["check", "--manifest", str(tmp_path / "missing.json")]) == 1
    assert "清单读取失败" in capsys.readouterr().err

    broken_manifest = tmp_path / "broken.json"
    broken_manifest.write_text("{", encoding="utf-8")
    assert main(["check", "--manifest", str(broken_manifest)]) == 1
    assert "清单读取失败" in capsys.readouterr().err

    bad_encoding = tmp_path / "bad_encoding.json"
    bad_encoding.write_bytes(b"\xff\xfe\x00")
    assert main(["check", "--manifest", str(bad_encoding)]) == 1
    assert "清单读取失败" in capsys.readouterr().err

    directory_output = tmp_path / "existing_dir"
    directory_output.mkdir()
    assert (
        main(
            [
                "manifest",
                "--repo",
                str(lab.root / "cli_repo"),
                "--base",
                "HEAD~1",
                "--head",
                "HEAD",
                "--owner",
                "cli-owner",
                "--out",
                str(directory_output),
            ]
        )
        == 2
    )
    assert capsys.readouterr().err.startswith("funcpatch:")


def test_validate_manifest_collects_all_problems():
    manifest = PatchManifest(
        owner="wrong",
        units=(
            PatchUnit(
                target="bad",
                kind="unknown",
                payload="",
                base_fingerprint="",
                references=(),
            ),
            PatchUnit(
                target="m:broken",
                kind="function",
                payload="def broken(:\n",
                base_fingerprint="",
            ),
            PatchUnit(
                target="m:dup",
                kind="function",
                payload="def dup():\n    return 1\n",
                base_fingerprint="fp",
            ),
            PatchUnit(
                target="m:dup",
                kind="function",
                payload="def dup():\n    return 2\n",
                base_fingerprint="fp",
            ),
        ),
        uncertainties=(),
    )
    result = validate_manifest(manifest, owner="expected")
    assert result.ok is False
    text = "\n".join(result.problems)
    assert "owner 未命中" in text
    assert "目标格式不合法" in text
    assert "未知替换种类" in text
    assert "替代实现为空" in text
    assert "缺少基线指纹" in text
    assert "语法错误" in text
    assert "重复目标" in text
    assert validate_manifest(PatchManifest(owner="ok")).to_dict() == {
        "ok": True,
        "problems": [],
    }
