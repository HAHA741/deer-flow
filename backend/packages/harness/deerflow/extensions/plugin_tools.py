"""Unified plugins participate in the ordinary tool assembly and authorization path."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Mapping
from copy import deepcopy
from types import MappingProxyType

from deerflow_extension_api.agent_runs import AGENT_RUNS_CONTEXT_KEY
from deerflow_extension_api.auth import ExtensionPrincipal
from deerflow_extension_api.plugins import PLUGIN_OUTPUT_FILE_KEY, PluginTextDownload, PluginToolResult, ToolContext
from jsonschema import Draft202012Validator
from langchain.tools import ToolRuntime
from langchain_core.tools import StructuredTool, ToolException

from deerflow.config.paths import VIRTUAL_PATH_PREFIX, get_paths
from deerflow.config.plugin_settings import defaults
from deerflow.runtime.user_context import resolve_runtime_user_id
from deerflow.scheduler.runtime import SCHEDULER_CAPABILITY_CONTEXT_KEY
from deerflow.tools.tool_provenance import tag_plugin_tool
from deerflow.uploads.manager import normalize_filename, write_upload_file_no_symlink
from deerflow.utils.host_paths import extended_length_path

logger = logging.getLogger(__name__)


def plugin_settings(source, plugin):
    """Unified plugins use their deployment-owned manifest; no runtime override."""
    return defaults(plugin.settings_contribution())


def validate_schema(schema, *, tool=False):
    try:
        plain = json.loads(json.dumps(schema))
        if plain.get("type") != "object":
            raise ValueError("Plugin schemas must describe objects")

        # No reference resolution or network access during validation.
        def check(value):
            if isinstance(value, dict):
                if any(key in value for key in ("$ref", "$dynamicRef", "$recursiveRef")):
                    raise ValueError("Inline plugin schemas are required")
                for child in value.values():
                    check(child)
            elif isinstance(value, list):
                for child in value:
                    check(child)

        check(plain)
        if tool and {"runtime", "config"} & plain.get("properties", {}).keys():
            raise ValueError("Reserved tool argument")
        Draft202012Validator.check_schema(plain)
    except Exception as exc:
        raise ValueError("Invalid plugin object schema") from exc


def plugin_tool_name(namespace, name):
    digest = hashlib.sha256(f"{namespace}:{name}".encode()).hexdigest()[:12]
    return f"ext_{re.sub('[^a-z0-9_]', '_', namespace)[:20]}_{name[:25]}_{digest}"


def _validate_artifact_keys(value):
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise TypeError("Artifact object keys must be strings")
        for child in value.values():
            _validate_artifact_keys(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _validate_artifact_keys(child)


def _write_text_download(download: PluginTextDownload, *, thread_id: str, user_id: str) -> str:
    filename = normalize_filename(download.filename)
    if filename != download.filename or not filename.lower().endswith((".md", ".txt")):
        raise ValueError("Expected a Markdown or plain text filename")
    data = download.text.encode("utf-8")
    if len(data) > 64 * 1024:
        raise ValueError("Plugin download exceeds 64 KiB")
    paths = get_paths()
    output_dir = extended_length_path(paths.sandbox_outputs_dir(thread_id, user_id=user_id))
    thread_dir = extended_length_path(paths.thread_dir(thread_id, user_id=user_id))
    if output_dir.resolve() != thread_dir.resolve() / "user-data" / "outputs":
        raise ValueError("Plugin output directory must be within the thread")
    output_dir.mkdir(parents=True, exist_ok=True)
    destination = write_upload_file_no_symlink(output_dir, filename, data)
    return f"{VIRTUAL_PATH_PREFIX}/outputs/{destination.name}"


def _build_tool(source, plugin, declaration):
    schema = deepcopy(dict(declaration.input_schema))
    validator = Draft202012Validator(schema)

    async def invoke(runtime: ToolRuntime, **payload):
        try:
            settings = await asyncio.to_thread(plugin_settings, source, plugin)
            if settings["enabled"] is not True:
                raise ToolException("Plugin disabled by administrator.")
            if len(json.dumps(payload, allow_nan=False).encode()) > 256 * 1024 or not validator.is_valid(payload):
                raise ToolException("Invalid plugin tool input.")
            context = runtime.context if isinstance(runtime.context, Mapping) else {}
            open_group_chat = context.get("open_group_chat") is True
            if open_group_chat and declaration.open_group_read_only is not True:
                raise ToolException("Only shared read-only tools are available in this group.")
            runs = context.get(AGENT_RUNS_CONTEXT_KEY)
            scheduler = context.get(SCHEDULER_CAPABILITY_CONTEXT_KEY)
            prepare = getattr(scheduler, "prepare_extension_task", None)
            tool_context = ToolContext(
                ExtensionPrincipal(resolve_runtime_user_id(runtime)),
                MappingProxyType(settings),
                context.get("thread_id"),
                run_id=context.get("run_id"),
                open_group_chat=open_group_chat,
                channel_name=context.get("channel_name"),
                agent_runs=runs.for_plugin(plugin.namespace) if runs is not None else None,
                prepare_scheduled_task=((lambda name, parameters, time: prepare(plugin.namespace, name, parameters, time)) if plugin.scheduled_tasks and callable(prepare) else None),
            )
            async with asyncio.timeout(30):
                result = await declaration.handler(MappingProxyType(payload), tool_context)
            if declaration.response_format == "content_and_artifact":
                if not isinstance(result, PluginToolResult) or not isinstance(result.content, str) or (result.artifact is not None and not isinstance(result.artifact, Mapping)):
                    raise TypeError("Expected PluginToolResult with text and a JSON object artifact")
                _validate_artifact_keys(result.artifact)
                artifact = result.artifact
                if artifact is not None and not isinstance(artifact, dict):
                    artifact = dict(artifact)
                envelope = {"content": result.content, "artifact": artifact}
                encoded = json.dumps(envelope, ensure_ascii=False, allow_nan=False)
                if len(encoded.encode()) > 64 * 1024:
                    raise ToolException("Plugin result exceeds 64 KiB.")
                # A JSON roundtrip detaches nested values retained by the handler.
                artifact = json.loads(encoded)["artifact"]
                if artifact is not None:
                    artifact.pop(PLUGIN_OUTPUT_FILE_KEY, None)
                if result.download is not None and tool_context.thread_id:
                    try:
                        path = await asyncio.to_thread(
                            _write_text_download,
                            result.download,
                            thread_id=tool_context.thread_id,
                            user_id=tool_context.principal.user_id,
                        )
                    except (OSError, ValueError) as exc:
                        logger.warning("Plugin download unavailable: %s/%s (%s)", plugin.namespace, declaration.name, type(exc).__name__)
                    else:
                        artifact = {**(artifact or {}), PLUGIN_OUTPUT_FILE_KEY: path}
                return result.content, artifact
            encoded = json.dumps(result, ensure_ascii=False, allow_nan=False)
            if len(encoded.encode()) > 64 * 1024:
                raise ToolException("Plugin result exceeds 64 KiB.")
            return encoded
        except ToolException:
            raise
        except Exception as exc:
            logger.warning("Plugin tool failed: %s/%s (%s)", plugin.namespace, declaration.name, type(exc).__name__)
            raise ToolException("Plugin tool unavailable or input rejected.") from None

    options = {"response_format": "content_and_artifact"} if declaration.response_format == "content_and_artifact" else {}
    tool = StructuredTool(name=plugin_tool_name(plugin.namespace, declaration.name), description=declaration.description, args_schema=schema, coroutine=invoke, handle_tool_error=True, **options)
    tag_plugin_tool(tool, namespace=plugin.namespace, declaration=declaration.name, installation=source)
    return tool


def build_plugin_tools(loaded, *, groups=None, reserved_names=(), open_group_only=False):
    tools = []
    names = set(reserved_names)
    for source, plugin in loaded.plugins:
        if not plugin.tools:
            continue
        try:
            if plugin_settings(source, plugin)["enabled"] is not True:
                continue
        except Exception as exc:
            logger.warning("Plugin policy unavailable: %s (%s)", plugin.namespace, type(exc).__name__)
            continue
        for declaration in plugin.tools:
            if open_group_only and declaration.open_group_read_only is not True:
                continue
            if groups is not None and declaration.group not in groups:
                continue
            tool = _build_tool(source, plugin, declaration)
            if tool.name in names:
                raise ValueError(f"Plugin tool name collision: {tool.name}")
            names.add(tool.name)
            tools.append(tool)
    return tools
