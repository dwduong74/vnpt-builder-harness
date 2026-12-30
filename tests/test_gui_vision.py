import base64
import io
import time
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw

from vnpt_harness.core.context import prune_old_images
from vnpt_harness.core.plan_state import TaskContract
from vnpt_harness.core.task_state import TaskState
from vnpt_harness.core.verifier import TwoStageVerifier
from vnpt_harness.core.workflow_executor import LocalWorkflow
from vnpt_harness.llm.gateway import OpenAIGatewayProvider, serialize_messages_openai
from vnpt_harness.tools.gui_patterns import color_blocks, matching_icons, row_centers
from vnpt_harness.tools.gui_vision import Frame
from vnpt_harness.tools.registry import ToolRegistry
from vnpt_harness.tools.remote_tools import RemoteUnifiedGuiTool
from vnpt_harness.types import ConversationMessage, ImageAttachment, ModelTier, ToolResult


def raw(color="white", dot=None, level=6):
    image = Image.new("RGB", (1280, 800), color)
    draw = ImageDraw.Draw(image)
    draw.line((0, 150, 1279, 150), fill="black")
    draw.line((400, 0, 400, 799), fill="black")
    if dot:
        image.putpixel(dot, (255, 255, 254))
    buf = io.BytesIO()
    image.save(buf, format="PNG", compress_level=level)
    return buf.getvalue()


def mock_gui(*frames, local_only=False):
    gui = RemoteUnifiedGuiTool(None, mode="x11_99", local_only=local_only)
    gui._run_container_actions = AsyncMock(side_effect=[
        {"image_b64": base64.b64encode(png).decode()} if png else {} for png in frames
    ])
    return gui


SHOT = {"action": "screenshot"}
CLICK = {"action": "click", "x": 160, "y": 200}
ZOOM = {"action": "zoom_region", "x1": 20, "y1": 20, "x2": 210, "y2": 110}


def test_local_projection_no_grid_and_exact_color_difference():
    initial = Frame.read(raw())
    same = Frame.read(raw(level=0), initial)
    assert same.unchanged
    frame = Frame.read(raw(dot=(701, 311)), same)
    info = frame.layout((100, 100, 900, 500), same)
    assert 150 in info["separator_candidates"] and 400 in info["column_candidates"]
    assert info["changed_pixels"] == 1
    assert info["changed_bbox"] == (701, 311, 702, 312)
    assert frame.layout((0, 0, 48, 48), same)["changed_pixels"] == 0


async def test_adaptive_images_and_telemetry():
    gui = mock_gui(raw(), raw(level=1), raw(dot=(500, 400)), raw("red"), raw("red"))
    state = TaskState(deadline=time.monotonic()+50)
    for args, expected in [(SHOT, "full"), (SHOT, "unchanged"), (CLICK, "delta"), (SHOT, "full"),
                           ({**SHOT, "observation": "full"}, "full")]:
        item = await gui.execute(args)
        state.observe("desktop_gui", args, item)
        assert item.metadata["gui_view"] == expected and not item.is_error
        if expected == "delta":
            assert item.images[0].width == 289 and "(356,324)" in item.content
            with Image.open(io.BytesIO(base64.b64decode(item.images[0].data_b64))) as crop:
                assert crop.getpixel((144, 76)) == (255, 255, 254)
        if expected == "unchanged":
            assert not item.images
    assert state.counters["gui_pixels"] == 3 * 1280 * 800 + 289 * 153
    assert state.counters["gui_source_pixels"] == 5 * 1280 * 800


async def test_delayed_refresh_never_replays_click():
    gui = mock_gui(raw(), raw(), raw(dot=(100, 80)))
    await gui.execute(SHOT)
    result = await gui.execute(CLICK)
    assert result.metadata["gui_view"] == "delta"
    assert [len(call.args[0]) for call in gui._run_container_actions.await_args_list] == [0, 1, 0]


async def test_local_only_blocks_explicit_images_and_invalid_region():
    gui = mock_gui(raw(), raw("red"), local_only=True)
    for args in ({**SHOT, "observation": "full"}, {**CLICK, "region": [100, 110, 300, 130]}):
        item = await gui.execute(args)
        assert not item.images and item.metadata["gui_view"] == "local"
    assert item.metadata["gui_layout"]["center_rgb"] == (255, 0, 0)
    assert (await gui.execute(ZOOM)).is_error
    assert (await gui.execute({**CLICK, "region": [-1, 0, 300, 300]})).is_error
    assert gui._run_container_actions.await_count == 2


async def test_zoom_refresh_after_uncaptured_action_and_auto_after_hidden_changes():
    gui = mock_gui(raw(), raw("blue"), raw("blue"), None, raw("red"))
    await gui.execute(SHOT)
    assert not (await gui.execute({**CLICK, "observation": "local"})).images
    assert (await gui.execute(SHOT)).metadata["gui_view"] == "full"
    await gui.execute({**CLICK, "screenshot_after": False})
    zoom = await gui.execute(ZOOM)
    with Image.open(io.BytesIO(base64.b64decode(zoom.images[0].data_b64))) as img:
        assert img.getpixel((20, 20))[0] > 240
    assert gui._run_container_actions.await_count == 5


@pytest.mark.parametrize("view", ["local", "unchanged", "delta", "skipped", "zoom"])
def test_partial_view_cannot_verify_gui_mutation(tmp_path, view):
    verifier = TwoStageVerifier(cwd=tmp_path, task_text="update", contract=TaskContract())
    verifier.note_tool_execution("desktop_gui", CLICK, "OK", False, gui_view="skipped")
    verifier.note_tool_execution("desktop_gui", SHOT, "OK", False, [object()] if view in ("delta", "zoom") else [],
                                 gui_view=view)
    assert "gui" in verifier.pending_channels
    verifier.note_tool_execution("desktop_gui", SHOT, "OK", False, [object()], gui_view="full")
    assert verifier.post_mutation_readback_verified


async def test_workflow_uses_unannotated_pixels_for_table():
    state = TaskState(deadline=time.monotonic()+50)
    gui = mock_gui(raw(), raw(dot=(202, 203)))

    class Registry:
        async def execute(self, name, args, **kwargs):
            assert name == "desktop_gui" and args["observation"] == "local"
            return await gui.execute(args, **kwargs)

    tool = LocalWorkflow(state, Registry(), None)
    step = {"tool": "gui_table_reader", "id": "info", "args": {"region": [100, 100, 500, 400]}}
    for _ in range(2):
        result = await tool.execute({"steps": [step]})
        assert not result.is_error and not result.images
    info = result.metadata["steps"][0][2].metadata["gui_layout"]
    assert info["changed_pixels"] == 1
    assert info["separator_candidates"] == [150]
    assert info["column_candidates"] == [400]


async def test_images_do_not_cross_task_boundaries():
    a, b = mock_gui(raw()), mock_gui(raw())
    assert (await a.execute(SHOT)).metadata["gui_view"] == "full"
    assert (await b.execute(SHOT)).metadata["gui_view"] == "full"


async def test_missing_frame_must_refresh_before_zoom():
    gui = mock_gui(raw(), None, raw("green"))
    await gui.execute(SHOT)
    missing = await gui.execute(CLICK)
    assert missing.is_error and not missing.images
    assert not (await gui.execute(ZOOM)).is_error
    assert gui._run_container_actions.await_count == 3


def test_only_exact_visual_matches_and_no_flat_templates():
    img = Image.new("RGB", (320, 200), "white")
    draw = ImageDraw.Draw(img)
    for y in (30, 65, 100):
        draw.rectangle((30, y, 49, y+19), fill="#1873DC")
        draw.rectangle((34, y+4, 45, y+15), fill="white")
        for x in range(95, 215, 8):
            draw.rectangle((x, y+4, x+3, y+15), fill="black")
    img.putpixel((43, 71), (255, 255, 254))
    assert matching_icons(img, img.crop((30, 30, 50, 50))) == [(40, 40), (40, 110)]
    assert matching_icons(img, img.crop((0, 0, 15, 15))) == []
    assert row_centers(img.crop((70, 20, 250, 160)), 20) == [39, 74, 109]
    draw.rectangle((20, 150, 99, 181), fill="#1977CB")
    assert (20, 150, 100, 182) in color_blocks(img.crop((10, 130, 160, 200)), 10, 130)


def test_local_mode_wire_suppresses_even_non_desktop_images():
    img = ImageAttachment(data_b64="QUJD")
    messages = [ConversationMessage(role="tool", tool_name="view_image", content="file", images=[img]),
                ConversationMessage(role="user", content="review", images=[img])]
    wire = serialize_messages_openai(messages, "system", allow_images=False)
    assert "QUJD" not in str(wire) and "image_url" not in str(wire)
    assert "file" in str(wire) and "review" in str(wire)
    assert str(serialize_messages_openai(messages, "system")).count("QUJD") == 2


def test_pruner_keeps_reference_for_delta_and_retires_old_screen():
    def message(label):
        return ConversationMessage(role="tool", tool_name="desktop_gui",
                                   images=[ImageAttachment(data_b64="QUJD", label=label)])
    history = [message("gui_screenshot"), message("gui_delta_1_1_40_40")]
    assert prune_old_images(history) == 0
    history.append(message("gui_click"))
    # Newer full view retires obsolete gui_delta_* crop while keeping up to max_images=2 full views
    assert prune_old_images(history) == 1
    assert [len(msg.images) for msg in history] == [1, 0, 1]
    history.append(message("gui_scroll"))
    assert prune_old_images(history) == 1
    assert [len(msg.images) for msg in history] == [0, 0, 1, 1]


@pytest.mark.parametrize("name", ["bash", "python_exec"])
async def test_external_script_invalidates_cached_gui(name):
    gui = mock_gui(raw(), raw("blue"))
    tools = ToolRegistry()
    tools.register(gui)
    script = AsyncMock()
    script.spec.name = name
    script.execute.return_value = ToolResult("OK")
    tools.register(script)
    await tools.execute("desktop_gui", SHOT)
    await tools.execute(name, {})
    assert not (await tools.execute("desktop_gui", ZOOM)).is_error
    assert gui._run_container_actions.await_count == 2
    await tools.close_all()
    assert gui._frame is None


@pytest.mark.parametrize("tier", list(ModelTier))
@pytest.mark.parametrize("stream", [False, True])
async def test_all_gateway_routes_obey_gui_lock(monkeypatch, tier, stream):
    provider = OpenAIGatewayProvider(base_url="", api_key="", client=AsyncMock())
    provider.allow_image_attachments = False
    transport = AsyncMock()
    monkeypatch.setattr(provider, "_call_streaming" if stream else "_call_non_streaming", transport)
    message = ConversationMessage(role="tool", tool_name="view_image", content="read",
                                  images=[ImageAttachment(data_b64="QUJD")])
    await provider.complete(model="test", tier=tier, messages=[message], system_prompt="", stream=stream)
    wire = transport.await_args.kwargs["wire_messages"]
    assert "QUJD" not in str(wire) and "image_url" not in str(wire)
    assert "read" in str(wire)
