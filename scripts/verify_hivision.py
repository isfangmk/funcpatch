"""用真实开源项目 HivisionIDPhotos 验证 funcpatch。

验证分两层：

1. 函数层：在独立 worktree 中检出基线 commit 作为部署环境，从 (base, head]
   生成清单，按模块应用后检查函数签名与返回值确实变成 head 版本，回滚后复原。
2. 服务层（真实运行）：分别启动两个 FastAPI 服务进程——一个不装补丁作为基线
   对照组，一个在导入前 bootstrap 补丁——用真实 HTTP 请求访问同一接口，比较
   返回结果；再验证部署环境源码被改过时整份清单被拒。

运行：
    python scripts/verify_hivision.py <path-to-HivisionIDPhotos> [base] [head]
"""

from __future__ import annotations

import importlib
import inspect
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

from funcpatch import PatchRejectedError, Registry, generate_manifest

HERE = Path(__file__).resolve().parent
MODULES = {"hivision.utils", "hivision.creator.layout_calculator"}


def _require(condition: object, message: str) -> None:
    """显式校验条件，避免 python -O 关闭 assert 后丢失验证。"""
    if not condition:
        raise RuntimeError(message)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, encoding="utf-8", check=True
    ).stdout


def _load(module: str):
    return importlib.import_module(module)


def _unload(repo: Path) -> None:
    for name in list(sys.modules):
        if name == "hivision" or name.startswith("hivision."):
            del sys.modules[name]
    importlib.invalidate_caches()
    if str(repo) in sys.path:
        sys.path.remove(str(repo))


def _parameters(func) -> list[str]:
    return list(inspect.signature(func).parameters)


# ---- 服务层：真实启动、真实 HTTP ----


def _free_port() -> int:
    """让内核分配一个空闲端口，避免撞上本机其它服务。"""
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _start_server(repo: Path, port: int, manifest: Path | None) -> subprocess.Popen:
    """启动真实的 FastAPI 服务进程；补丁在服务进程内 bootstrap。"""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(repo), *sys.path])}
    command = [
        sys.executable,
        str(HERE / "hivision_serve.py"),
        "--port",
        str(port),
    ]
    if manifest is not None:
        command += ["--manifest", str(manifest)]
    process = subprocess.Popen(
        command,
        cwd=repo,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    # 就绪判定用 /openapi.json：只有真正的 FastAPI 服务会返回含接口表的 JSON，
    # 撞上本机其它进程时不会误判成功。
    for _ in range(160):
        if process.poll() is not None:
            output = process.stdout.read() if process.stdout else ""
            raise RuntimeError(f"服务启动失败：\n{output}")
        try:
            response = httpx.get(f"http://127.0.0.1:{port}/openapi.json", timeout=1.0)
            if response.status_code == 200 and "set_kb" in response.text:
                return process
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    process.terminate()
    raise RuntimeError("服务启动超时")


def _stop_server(process: subprocess.Popen) -> str:
    process.terminate()
    try:
        output, _ = process.communicate(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        output, _ = process.communicate()
    return output or ""


def _sample_jpeg() -> bytes:
    """造一张真实可解码的 JPEG，作为上传文件。"""
    import io

    import numpy as np
    from PIL import Image

    pixels = np.zeros((240, 180, 3), np.uint8)
    pixels[:, :, 0] = np.linspace(0, 255, 180, dtype=np.uint8)[None, :]
    pixels[:, :, 1] = np.linspace(0, 255, 240, dtype=np.uint8)[:, None]
    buffer = io.BytesIO()
    Image.fromarray(pixels).save(buffer, format="JPEG", quality=95)
    return buffer.getvalue()


def _post_set_kb(port: int, image: bytes) -> dict:
    response = httpx.post(
        f"http://127.0.0.1:{port}/set_kb",
        files={"input_image": ("photo.jpg", image, "image/jpeg")},
        data={"kb": "50"},
        timeout=60.0,
    )
    response.raise_for_status()
    return response.json()


def _check_service(repo: Path, manifest_path: Path, base_port: int, patched_port: int) -> None:
    image = _sample_jpeg()

    print("\n== 服务层：基线对照 ==")
    baseline = _start_server(repo, base_port, None)
    try:
        baseline_result = _post_set_kb(base_port, image)
    finally:
        _stop_server(baseline)
    print(
        f"基线 /set_kb -> status={baseline_result.get('status')} "
        f"base64 前缀={baseline_result.get('image_base64', '')[:32]!r}"
    )
    _require(baseline_result.get("status") is True, "基线服务 /set_kb 失败")
    baseline_b64 = baseline_result["image_base64"]
    _require(
        not baseline_b64.startswith("data:image"),
        "基线版本不应带 data URL 前缀",
    )

    print("\n== 服务层：加载补丁清单 ==")
    patched = _start_server(repo, patched_port, manifest_path)
    try:
        patched_result = _post_set_kb(patched_port, image)
    finally:
        log = _stop_server(patched)
    print("服务进程日志：")
    for line in log.splitlines():
        print(f"  {line}")
    print(
        f"补丁后 /set_kb -> status={patched_result.get('status')} "
        f"base64 前缀={patched_result.get('image_base64', '')[:32]!r}"
    )
    _require(patched_result.get("status") is True, "补丁服务 /set_kb 失败")
    patched_b64 = patched_result["image_base64"]
    # head 版本的 resize_image_to_kb_base64 会加 data URL 前缀；
    # 若补丁没生效，这里拿到的仍是基线结果，断言会失败。
    _require(
        patched_b64.startswith("data:image/png;base64,"),
        "补丁未在真实服务中生效",
    )
    _require(patched_b64 != baseline_b64, "补丁后输出与基线完全相同")
    print("真实服务中接口行为已切换为 head 版本。")


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    source_repo = Path(argv[1]).resolve()
    base = argv[2] if len(argv) > 2 else "HEAD~100"
    head = argv[3] if len(argv) > 3 else "HEAD"
    base_sha = _git(source_repo, "rev-parse", base).strip()
    head_sha = _git(source_repo, "rev-parse", head).strip()

    print(f"仓库 {source_repo}")
    print(f"范围 {base_sha[:10]}..{head_sha[:10]}")
    manifest = generate_manifest(source_repo, base_sha, head_sha, owner="hivision_test")
    print(f"单元 {len(manifest.units)} 个，盲区 {len(manifest.uncertainties)} 处")
    for uncertainty in manifest.uncertainties:
        print(f"  ! {uncertainty.kind} @ {uncertainty.site}")

    temp_root = Path.cwd() / ".tmp"
    temp_root.mkdir(parents=True, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix="verify_hivision_", dir=temp_root) as temp_dir:
            work = Path(temp_dir)
            deploy_repo = work / "repo"
            # 用独立 worktree 部署基线版本，不改动源仓库的工作区与当前分支。
            _git(source_repo, "worktree", "add", "--detach", str(deploy_repo), base_sha)
            sys.path.insert(0, str(deploy_repo))
            try:
                manifest_path = work / "manifest.json"
                manifest_path.write_text(
                    json.dumps(manifest.to_dict(), ensure_ascii=False), encoding="utf-8"
                )

                import numpy as np

                utils = _load("hivision.utils")
                layout = _load("hivision.creator.layout_calculator")
                image = np.zeros((120, 90, 3), np.uint8)

                # ---- 函数层：基线行为 ----
                before = utils.resize_image_to_kb(image, str(work / "base.jpg"), 10)
                before_params = _parameters(layout.generate_layout_image)
                print(f"\n补丁前 resize_image_to_kb 返回 {type(before).__name__}")
                print(f"补丁前 generate_layout_image 参数 {before_params}")
                _require(before is None, "基线 resize_image_to_kb 应返回 None")
                _require("crop_line" not in before_params, "基线不应包含 crop_line 参数")
                _require(
                    not hasattr(utils, "save_image_dpi_to_bytes"),
                    "基线不应包含 save_image_dpi_to_bytes",
                )

                # ---- 函数层：应用 ----
                registry = Registry(manifest, selected_owner="hivision_test", strict=True)
                _require(registry.apply(MODULES), "清单应用失败")
                print(f"\n已应用 {len(registry.applied_targets)} 个单元：")
                for target in registry.applied_targets:
                    print(f"  {target}")

                after = utils.resize_image_to_kb(image, str(work / "head.jpg"), 10)
                after_params = _parameters(layout.generate_layout_image)
                print(
                    f"\n补丁后 resize_image_to_kb 返回 {type(after).__name__}（{len(after)} 字节）"
                )
                print(f"补丁后 generate_layout_image 参数 {after_params}")
                _require(isinstance(after, bytes), "补丁后 resize_image_to_kb 应返回 bytes")
                _require("crop_line" in after_params, "补丁后应包含 crop_line 参数")
                # 新助手随单元部署在替换实现的命名空间里，不写进目标模块的全局
                _require(
                    not hasattr(utils, "save_image_dpi_to_bytes"),
                    "助手函数不应写进目标模块全局",
                )

                canvas = layout.generate_layout_image(
                    np.zeros((413, 295, 3), np.uint8), [(0, 0)], False, crop_line=True
                )
                print(f"crop_line=True -> 画布 {canvas.shape}")
                _require(canvas.shape == (1205, 1795, 3), "画布尺寸与 head 版本不一致")

                # ---- 函数层：回滚 ----
                reverted = registry.revert_all()
                print(f"\n回滚 {reverted} 个单元")
                _require(
                    utils.resize_image_to_kb(image, str(work / "again.jpg"), 10) is None,
                    "回滚后 resize_image_to_kb 未恢复",
                )
                _require(
                    _parameters(layout.generate_layout_image) == before_params,
                    "回滚后 generate_layout_image 签名未恢复",
                )
                _unload(deploy_repo)

                # ---- 服务层：真实启动、真实 HTTP ----
                _check_service(
                    deploy_repo,
                    manifest_path,
                    base_port=_free_port(),
                    patched_port=_free_port(),
                )

                # ---- 失败安全：部署环境里的目标被改过，整份拒绝且不留半成品 ----
                drifted = work / "drifted"
                shutil.copytree(deploy_repo / "hivision", drifted / "hivision")
                utils_file = drifted / "hivision" / "utils.py"
                original = utils_file.read_text(encoding="utf-8")
                marker = "    quality = 95"
                _require(marker in original, "基线源码缺少预期的漂移标记")
                # 改一处会改变函数语义的语句（注释不改变指纹，不能用来模拟漂移）
                utils_file.write_text(
                    original.replace(marker, "    quality = 60", 1), encoding="utf-8"
                )
                sys.path.insert(0, str(drifted))
                try:
                    _load("hivision")
                    drifted_utils = _load("hivision.utils")
                    drifted_registry = Registry(
                        manifest, selected_owner="hivision_test", strict=True
                    )
                    try:
                        drifted_registry.apply(MODULES)
                    except PatchRejectedError as exc:
                        print(f"\n基线漂移被拒绝：{exc}")
                    else:
                        raise RuntimeError("部署环境的实现已变化，补丁不应应用")
                    _require(
                        drifted_registry.applied_targets == (),
                        "基线漂移后不应留下已应用目标",
                    )
                    _require(
                        drifted_utils.resize_image_to_kb(image, str(work / "d.jpg"), 10) is None,
                        "基线漂移后目标应保持原实现",
                    )
                finally:
                    _unload(drifted)

                print("真实项目验证通过。")
                return 0
            finally:
                _unload(deploy_repo)
                try:
                    _git(source_repo, "worktree", "remove", "--force", str(deploy_repo))
                except Exception:
                    shutil.rmtree(deploy_repo, ignore_errors=True)
                    try:
                        _git(source_repo, "worktree", "prune")
                    except Exception:
                        pass
    finally:
        try:
            temp_root.rmdir()
        except OSError:
            pass


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
