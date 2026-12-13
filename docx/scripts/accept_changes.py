"""Accept all tracked changes in a DOCX file using LibreOffice.

Requires LibreOffice (soffice) to be installed.
"""

import argparse
import logging
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

from office.soffice import block_untrusted_links, get_soffice_env

logger = logging.getLogger(__name__)

# ローカル追記（Windows）: "/tmp/..." と "file:///tmp/..." は Windows では使えない場所になるので、
# OS の一時フォルダの下に置き、URL は as_uri() で作る（TMPDIR の無い Linux では従来どおり /tmp の下）
LIBREOFFICE_PROFILE = Path(tempfile.gettempdir()) / "libreoffice_docx_profile"
PROFILE_URL = LIBREOFFICE_PROFILE.as_uri()
MACRO_DIR = LIBREOFFICE_PROFILE / "user" / "basic" / "Standard"

ACCEPT_CHANGES_MACRO = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE script:module PUBLIC "-//OpenOffice.org//DTD OfficeDocument 1.0//EN" "module.dtd">
<script:module xmlns:script="http://openoffice.org/2000/script" script:name="Module1" script:language="StarBasic">
    Sub AcceptAllTrackedChanges()
        Dim document As Object
        Dim dispatcher As Object

        document = ThisComponent.CurrentController.Frame
        dispatcher = createUnoService("com.sun.star.frame.DispatchHelper")

        dispatcher.executeDispatch(document, ".uno:AcceptAllTrackedChanges", "", 0, Array())
        ThisComponent.store()
        ThisComponent.close(True)
    End Sub
</script:module>"""


def accept_changes(
    input_file: str,
    output_file: str,
) -> tuple[None, str]:
    input_path = Path(input_file)
    output_path = Path(output_file)

    if not input_path.exists():
        return None, f"Error: Input file not found: {input_file}"

    if not input_path.suffix.lower() == ".docx":
        return None, f"Error: Input file is not a DOCX file: {input_file}"

    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(input_path, output_path)
    except Exception as e:
        return None, f"Error: Failed to copy input file to output location: {e}"

    if not _setup_libreoffice_macro():
        return None, "Error: Failed to setup LibreOffice macro"

    # ローカル追記: このスクリプトは run_soffice を通らないので、文書を開く前にリンクの読み込みを止める
    try:
        block_untrusted_links(LIBREOFFICE_PROFILE)
    except OSError as e:
        return None, f"Error: Could not block untrusted links in the LibreOffice profile: {e}"

    cmd = [
        "soffice",
        "--headless",
        f"-env:UserInstallation={PROFILE_URL}",
        "--norestore",
        "vnd.sun.star.script:Standard.Module1.AcceptAllTrackedChanges?language=Basic&location=application",
        str(output_path.absolute()),
    ]

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env=get_soffice_env(),
        )
    except subprocess.TimeoutExpired:
        result = None  # ローカル追記: 時間切れでも成功と決めつけず、下で出力を確かめる

    if result is not None and result.returncode != 0:
        return None, f"Error: LibreOffice failed: {result.stderr}"

    # ローカル追記: LibreOffice は黙ってマクロを動かさないことがある（プロファイルの設定ファイルが
    # 空の状態からの初回で実測）ので、出力に変更履歴が残っていないかを確かめてから成功と言う
    left = _tracked_changes_left(output_path)
    if left:
        note = "LibreOffice timed out after 30 seconds. " if result is None else ""
        return None, f"Error: {note}{left}"

    return (
        None,
        f"Successfully accepted all tracked changes: {input_file} -> {output_file}",
    )


# ローカル追記: 変更履歴の要素（挿入・削除・移動・セル・書式や表の変更）。delText や moveFromRangeStart は含めない。
# セル・表の印も承諾の後に LibreOffice が消すことを実測済み
_TRACKED_CHANGE = re.compile(rb"<(?:[\w.-]+:)?(?:ins|del|moveFrom|moveTo|cell(?:Ins|Del|Merge)|\w+Change)[\s/>]")
# 承諾の対象になる部品（本文・ヘッダー・フッター・脚注・コメント）。定型句（glossary）などは見ない
_ACCEPTED_PART = re.compile(r"word/(?:document|header|footer|footnotes|endnotes|comments)\w*\.xml")
_MAX_PART_BYTES = 256 * 1024 * 1024


def _tracked_changes_left(path: Path) -> str | None:
    """出力の本文などの部品に変更履歴が残っていれば、その説明を返す（ローカル追記）。"""
    try:
        with zipfile.ZipFile(path) as package:
            for info in package.infolist():  # 同じ名前の部品が重なっていても全部見る
                if not _ACCEPTED_PART.fullmatch(info.filename.lower()):
                    continue
                if info.file_size > _MAX_PART_BYTES:
                    return f"{info.filename} of {path} is too large to check that the tracked changes were accepted"
                if _TRACKED_CHANGE.search(package.read(info)):
                    return (
                        f"Tracked changes are still in {info.filename} of {path}; LibreOffice did not accept them. "
                        f"Run it again; if the same happens, delete {LIBREOFFICE_PROFILE} and check that the "
                        "document is not protected against accepting tracked changes."
                    )
    except Exception as e:  # 壊れた・暗号化された・未対応の圧縮など、読めなければ成功とは言わない
        return f"Could not read {path} to check that the tracked changes were accepted: {e}"
    return None


def _setup_libreoffice_macro() -> bool:
    macro_dir = Path(MACRO_DIR)
    macro_file = macro_dir / "Module1.xba"

    if macro_file.exists() and "AcceptAllTrackedChanges" in macro_file.read_text():
        return True

    if not macro_dir.exists():
        subprocess.run(
            [
                "soffice",
                "--headless",
                f"-env:UserInstallation={PROFILE_URL}",
                "--terminate_after_init",
            ],
            capture_output=True,
            timeout=10,
            check=False,
            env=get_soffice_env(),
        )
        macro_dir.mkdir(parents=True, exist_ok=True)

    try:
        macro_file.write_text(ACCEPT_CHANGES_MACRO)
        return True
    except Exception as e:
        logger.warning(f"Failed to setup LibreOffice macro: {e}")
        return False


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Accept all tracked changes in a DOCX file"
    )
    parser.add_argument("input_file", help="Input DOCX file with tracked changes")
    parser.add_argument(
        "output_file", help="Output DOCX file (clean, no tracked changes)"
    )
    args = parser.parse_args()

    _, message = accept_changes(args.input_file, args.output_file)
    print(message)

    if "Error" in message:
        raise SystemExit(1)
