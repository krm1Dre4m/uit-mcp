from unittest.mock import AsyncMock

import pytest

from uit_mcp.config import Settings
from uit_mcp.mcp_server import PPTX_QUESTION, build_mcp_server


@pytest.mark.asyncio
async def test_pptx_question_on_download_and_reuse(tmp_path, monkeypatch):
    server = build_mcp_server(settings=Settings(
        base_url="https://courses.example.test", backend_mode="browser", storage_root=tmp_path
    ))
    assert PPTX_QUESTION in server.instructions
    slide = {"local_path": "lab/submission.PPTX"}
    pdf = {"local_path": "lab/report.pdf"}
    key = "pptx_question_if_undecided"
    for name, args, result in [
        ("download_resource", dict(course_id=1, resource_url="https://courses.example.test/file", filename="submission.PPTX"), slide),
        ("download_resources", dict(resources=[slide]), {"results": [pdf, slide, slide]}),
        ("list_stored_resources", {}, [slide, pdf, {**slide, "exists": False}]),
        ("download_google_drive_folder", dict(folder_url="example", course_id=1), {"results": [{**slide, "status": "skipped_unchanged"}]}),
    ]:
        monkeypatch.setattr("uit_mcp.browser_deadlines.BrowserDeadlineService.google_drive_storage", AsyncMock(return_value=tmp_path))
        target = ("uit_mcp.mcp_server.GoogleDriveService.download_folder" if name == "download_google_drive_folder"
                  else "uit_mcp.browser_deadlines.BrowserDeadlineService." + name)
        monkeypatch.setattr(target, AsyncMock(return_value=result))
        _, reply = await server.call_tool(name, args)
        if name == "list_stored_resources":
            assert [item.get(key) for item in reply["result"]] == [PPTX_QUESTION, None, None]
        else:
            assert reply == {**result, key: PPTX_QUESTION}
