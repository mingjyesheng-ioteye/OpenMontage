"""ComfyUI video generation via a local or remote ComfyUI server.

Supports text-to-video and image-to-video using WAN 2.2 14B with
4-step LightX2V LoRA acceleration.  Custom workflows are accepted
via the ``workflow_json`` input.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import requests

from tools.base_tool import (
    BaseTool,
    Determinism,
    ExecutionMode,
    ResourceProfile,
    RetryPolicy,
    ToolResult,
    ToolRuntime,
    ToolStability,
    ToolStatus,
    ToolTier,
)
from tools._comfyui.client import ComfyUIClient, ComfyUIError
from tools._comfyui.metadata import (
    BUNDLED_MODEL_STACKS,
    COMFYUI_SETUP_OFFER,
    missing_models_payload,
    model_stack,
    workflow_hash,
)
from tools.video._shared import probe_output

_WORKFLOWS = Path(__file__).resolve().parent.parent / "_comfyui" / "workflows"

# Output node IDs in the bundled workflows
_T2V_OUTPUT_NODE = "16"
_I2V_OUTPUT_NODE = "108"

# Models required by the bundled WAN 2.2 workflows
_REQUIRED_MODELS_COMMON = [
    "umt5_xxl_fp8_e4m3fn_scaled.safetensors",
]
_REQUIRED_MODELS_I2V = [
    *_REQUIRED_MODELS_COMMON,
    "wan2.2_i2v_high_noise_14B_fp8_scaled.safetensors",
    "wan2.2_i2v_low_noise_14B_fp8_scaled.safetensors",
    "wan_2.1_vae.safetensors",
    "wan2.2_i2v_lightx2v_4steps_lora_v1_high_noise.safetensors",
    "wan2.2_i2v_lightx2v_4steps_lora_v1_low_noise.safetensors",
]
_REQUIRED_MODELS_T2V = [
    *_REQUIRED_MODELS_COMMON,
    "wan2.2_t2v_high_noise_14B_fp8_scaled.safetensors",
    "wan2.2_t2v_low_noise_14B_fp8_scaled.safetensors",
    "wan_2.1_vae.safetensors",
    "wan2.2_t2v_lightx2v_4steps_lora_v1.1_high_noise.safetensors",
    "wan2.2_t2v_lightx2v_4steps_lora_v1.1_low_noise.safetensors",
]

# Bundled MiniMax H3 open-weight stacks (GGUF denoisers + native audio).
# ComfyUI-GGUF loads the denoiser; the Qwen3-VL text encoder must be the
# ComfyUI-format safetensors because CLIPLoaderGGUF is llama.cpp-based and
# rejects MiniMax H3 / Qwen3-VL GGUF text encoders.
#
# fl2va = text plus zero/one/two anchor frames (bundled text-to-video path).
# ref2va = reference-image conditioned (identity/style carried through sampling).
_H3_FAMILIES: dict[str, dict[str, Any]] = {
    "minimax_h3_local_gguf": {
        "workflow": "minimax-h3-fl2va-hyperflow-flash-gguf-t2v.json",
        "workflow_key": "minimax-h3-fl2va-hyperflow-flash-gguf",
        "output_node": "14",
        "denoiser": "minimax_h3_fl2va_hyperflow_flash_14b-Q4_K_M.gguf",
        "model_name": "minimax-h3-fl2va-hyperflow-flash-14b-q4_k_m-gguf",
        "requires_reference": False,
        "default_steps": 6,
        "min_steps": 4,
        "max_steps": 8,
    },
    "minimax_h3_ref2va_gguf": {
        "workflow": "minimax-h3-ref2va-gguf-i2v.json",
        "workflow_key": "minimax-h3-ref2va-gguf",
        "output_node": "14",
        "denoiser": "minimax_h3_ref2va_pruned-Q8_0.gguf",
        "model_name": "minimax-h3-ref2va-pruned-q8_0-gguf",
        "requires_reference": True,
    },
}

_H3_SHARED_MODELS = [
    "qwen3vl_32b_minimax_h3_int8_convrot.safetensors",
    "minimax_h3_video_vae_fp16.safetensors",
    "minimax_h3_audio_vae_fp32.safetensors",
]

for _h3_spec in _H3_FAMILIES.values():
    _h3_spec["required_models"] = [_h3_spec["denoiser"], *_H3_SHARED_MODELS]

# MiniMax H3 renders 24 fps and snaps frame counts up to its 17k+5 grid.
_H3_FPS = 24


def h3_frame_count(retained_frames: int) -> int:
    """Cover an edit interval on H3's native grid without shortening it."""
    if retained_frames < 1 or retained_frames > 345:
        raise ValueError("H3 shot intervals must contain 1-345 retained frames.")
    return max(124, 5 + ((retained_frames - 5 + 16) // 17) * 17)


def h3_workflow_profiles() -> dict[str, dict[str, Any]]:
    """Public bundled workflow contracts, independent of server availability."""
    return {
        family: {
            "required_models": list(spec["required_models"]),
            "required_nodes": sorted({
                node["class_type"]
                for node in ComfyUIClient.load_workflow(_WORKFLOWS / spec["workflow"]).values()
            }),
            "workflow": str(_WORKFLOWS / spec["workflow"]),
            "requires_reference": spec["requires_reference"],
            "fps": 24,
            "min_num_frames": 124,
            "max_num_frames": 345,
            "frame_step": 17,
            "frame_offset": 5,
            "resolution_multiple": 32,
            "adapter": "native_h3",
        }
        for family, spec in _H3_FAMILIES.items()
    }


def _snap32(value: Any) -> int:
    """Round *value* down to a multiple of 32 (H3/Qwen latent grid)."""
    value = max(32, int(value))
    return max(32, (value // 32) * 32)


def _h3_length(inputs: dict[str, Any]) -> int:
    """Frame count on MiniMax H3's 17k+5 grid (124 = ~5.17 s at 24 fps).

    Prefers an explicit ``num_frames``; otherwise derives the count from
    ``duration`` seconds at H3's native 24 fps.
    """
    if inputs.get("num_frames"):
        target = int(inputs["num_frames"])
    else:
        target = round(float(inputs.get("duration", 5)) * _H3_FPS)
    target = max(5, target)
    if (target - 5) % 17 == 0:
        return target
    return 5 + ((target - 5 + 16) // 17) * 17


_RESOURCE_PROFILES = {
    "provider_floor": {
        "vram_mb": 8000,
        "ram_mb": 16000,
        "applies_to": (
            "ComfyUI provider availability and low-VRAM custom workflows. "
            "Actual requirements depend on workflow_json/workflow_path."
        ),
    },
    "bundled_wan22_14b_fp8": {
        "vram_mb": 16000,
        "ram_mb": 32000,
        "applies_to": (
            "Bundled WAN 2.2 14B FP8 T2V/I2V workflows. This is not a "
            "ComfyUI provider-wide requirement."
        ),
    },
    "low_vram_custom_workflows": {
        "vram_mb": "8000-12000",
        "ram_mb": "16000-32000",
        "examples": [
            "Wan 2.1 1.3B",
            "LTX-Video / LTXV FP8 or quantized workflows",
            "Wan 2.2 GGUF / quantized community workflows",
        ],
    },
}


class ComfyUIVideo(BaseTool):
    name = "comfyui_video"
    version = "0.2.0"
    tier = ToolTier.GENERATE
    capability = "video_generation"
    provider = "comfyui"
    stability = ToolStability.EXPERIMENTAL
    execution_mode = ExecutionMode.SYNC
    determinism = Determinism.SEEDED
    runtime = ToolRuntime.LOCAL_GPU

    dependencies = []
    setup_offer = COMFYUI_SETUP_OFFER
    install_instructions = (
        "Start a ComfyUI server and set COMFYUI_SERVER_URL "
        "(default http://localhost:8188).\n"
        "Bundled local WAN requires WAN 2.2 models and LightX2V LoRAs. Local "
        "MiniMax H3 requires its official model stack and exported API workflow; "
        "model_family=minimax_h3_local_gguf ships a bundled HyperFlow Flash GGUF "
        "fl2va workflow (ComfyUI-GGUF, 6-step, 24 fps, native stereo audio).\n"
        "Gemini Omni, Seedance 2.5, and MiniMax H3 Partner Nodes require a "
        "logged-in Comfy account, credits, and network access.\n"
        "Running a separate ComfyUI instance for video? Set COMFYUI_VIDEO_SERVER_URL "
        "instead -- it takes priority over COMFYUI_SERVER_URL for this tool only."
    )
    agent_skills = [
        "comfyui",
        "gemini-omni",
        "seedance-2-5",
        "minimax-h3",
        "ai-video-gen",
        "ltx2",
    ]

    capabilities = ["text_to_video", "image_to_video"]
    supports = {
        "seed": True,
        "reference_image": True,
        "custom_workflow": True,
        "custom_output_node": True,
        "offline": True,
        "gemini_omni_flash_partner_node": True,
        "seedance_2_5_partner_node": True,
        "minimax_h3_partner_node": True,
        "minimax_h3_local_weights": True,
        "minimax_h3_local_gguf_bundled": True,
    }
    best_for = [
        "local GPU video generation without API costs",
        "Blackwell / DGX Spark hardware where diffusers is unsupported",
        "image-to-video with WAN 2.2 14B (4-step accelerated)",
        "text-to-video with WAN 2.2 14B (4-step accelerated)",
        "custom low-VRAM ComfyUI workflows on 8GB-12GB GPUs",
        "ComfyUI Partner Node workflows for Gemini Omni Flash, Seedance 2.5, and MiniMax H3",
        "open-weight MiniMax H3 custom workflows with native stereo audio",
    ]
    not_good_for = [
        "setups without a running ComfyUI server",
        "CPU-only machines",
        "running the bundled WAN 2.2 14B FP8 workflows on GPUs below 16GB VRAM",
    ]
    fallback = "wan_video"
    fallback_tools = ["wan_video", "hunyuan_video", "ltx_video_local", "kling_video"]

    input_schema = {
        "type": "object",
        "required": ["prompt"],
        "properties": {
            "prompt": {
                "type": "string",
                "description": "Text prompt for video generation",
            },
            "operation": {
                "type": "string",
                "enum": ["text_to_video", "image_to_video"],
                "default": "text_to_video",
            },
            "model_family": {
                "type": "string",
                "enum": [
                    "wan2.2",
                    "gemini_omni_flash",
                    "seedance_2.5",
                    "minimax_h3_api",
                    "minimax_h3_local",
                    "minimax_h3_local_gguf",
                    "minimax_h3_ref2va_gguf",
                    "ltx_2.5_local",
                ],
                "default": "wan2.2",
                "description": (
                    "Built-in execution family. The three *_api/hosted families use "
                    "ComfyUI Partner Nodes and credits; minimax_h3_local uses open weights "
                    "through a caller-supplied official/custom workflow; "
                    "minimax_h3_local_gguf runs the bundled unsloth GGUF fl2va workflow "
                    "(text-to-video, ComfyUI-GGUF, native stereo audio, 24 fps); "
                    "minimax_h3_ref2va_gguf runs the bundled reference-conditioned GGUF "
                    "workflow and requires a reference image."
                ),
            },
            "reference_image_path": {
                "type": "string",
                "description": "Local path to reference image (for image_to_video)",
            },
            "reference_image_paths": {
                "type": "array", "maxItems": 9,
                "items": {"type": "string"},
                "description": "Ordered identity references for bundled H3 ref2va; prompt tags use Picture 1-9.",
            },
            "last_frame_path": {
                "type": "string",
                "description": "Optional last-frame composition anchor for bundled H3 fl2va.",
            },
            "reference_image_url": {
                "type": "string",
                "description": "URL of reference image (for image_to_video, downloaded first)",
            },
            "width": {
                "type": "integer",
                "default": 832,
                "description": "T2V default 832, I2V default 640",
            },
            "height": {
                "type": "integer",
                "default": 480,
                "description": "T2V default 480, I2V default 640",
            },
            "num_frames": {
                "type": "integer",
                "default": 81,
                "description": "81 frames = 5s at 16fps",
            },
            "steps": {
                "type": "integer",
                "default": 6,
                "description": (
                    "Sampling steps for the bundled MiniMax H3 GGUF path "
                    "(HyperFlow Flash accepts 4-8; 6 balances speed and quality). "
                    "Ignored by the bundled WAN 2.2 4-step workflows."
                ),
            },
            "duration": {
                "type": "integer",
                "minimum": 3,
                "maximum": 30,
                "default": 5,
                "description": "Partner Node duration; bundled WAN still uses num_frames.",
            },
            "aspect_ratio": {
                "type": "string",
                "enum": ["21:9", "16:9", "4:3", "1:1", "3:4", "9:16"],
                "default": "16:9",
            },
            "resolution": {
                "type": "string",
                "enum": ["480p", "720p", "768P", "2K"],
                "default": "720p",
            },
            "generate_audio": {"type": "boolean", "default": True},
            "seed": {"type": "integer", "description": "Random if omitted"},
            "output_path": {"type": "string", "description": "Where to save the video"},
            "workflow_json": {
                "type": "string",
                "description": "Optional full ComfyUI workflow JSON. Requires output_node.",
            },
            "workflow_path": {
                "type": "string",
                "description": "Optional path to a ComfyUI workflow JSON file. Requires output_node.",
            },
            "output_node": {
                "type": "string",
                "description": "ComfyUI output node ID for custom workflow_json/workflow_path.",
            },
            "workflow_name": {
                "type": "string",
                "description": "Optional human-readable provenance label for a custom workflow.",
            },
            "workflow_model": {
                "type": "string",
                "description": "Optional model/provenance label for a custom workflow.",
            },
            "workflow_model_stack": {
                "type": "array",
                "description": (
                    "Optional provenance metadata for custom workflow dependencies. "
                    "Items should include name, role, quantization, scheduler, "
                    "and LoRA strengths when known."
                ),
                "items": {"type": "object"},
            },
            "timeout_seconds": {
                "type": "integer",
                "description": (
                    "How long to wait for the ComfyUI job to finish before giving up. "
                    "Default 3600s (1hr) covers slow/local GPUs and non-accelerated "
                    "custom workflows; raise it further for large frame counts or "
                    "high resolutions. On timeout the job is NOT cancelled server-side "
                    "and the error's data.prompt_id can be passed back via "
                    "resume_prompt_id to keep waiting without resubmitting."
                ),
            },
            "resume_prompt_id": {
                "type": "string",
                "description": (
                    "A prompt_id from a previous timed-out call (see error data on "
                    "timeout). Skips resubmission and just resumes waiting/downloading."
                ),
            },
        },
    }

    resource_profile = ResourceProfile(
        cpu_cores=2,
        ram_mb=16000,
        vram_mb=8000,
        disk_mb=2000,
        network_required=False,
    )
    retry_policy = RetryPolicy(max_retries=1, retryable_errors=["timeout"])
    idempotency_key_fields = [
        "prompt",
        "operation",
        "width",
        "height",
        "num_frames",
        "seed",
    ]
    side_effects = ["writes video file to output_path"]
    user_visible_verification = [
        "Watch generated clip for motion coherence and artifacts"
    ]

    def __init__(self) -> None:
        self._client = ComfyUIClient(capability="video")
        self._last_progress_log = 0.0

    def _log_progress(self, data: dict) -> None:
        """Print a throttled progress line for long video renders.

        Video jobs can run for tens of minutes; without this the process
        looks hung. Throttled to once per 10s since ComfyUI pushes a
        ``progress`` event per sampling step, which would otherwise flood
        stdout on fast GPUs.
        """
        callback = getattr(self, "_progress_callback", None)
        if callable(callback):
            callback(data)
        now = time.monotonic()
        if now - self._last_progress_log < 10:
            return
        self._last_progress_log = now
        value, max_value = data.get("value"), data.get("max")
        if value is not None and max_value:
            print(f"[comfyui_video] step {value}/{max_value}")

    def get_status(self) -> ToolStatus:
        if not self._client.is_available():
            return ToolStatus.UNAVAILABLE
        statuses = self.operation_statuses()
        if any(status == "available" for status in statuses.values()):
            return ToolStatus.AVAILABLE
        if statuses:
            return ToolStatus.DEGRADED
        return ToolStatus.UNAVAILABLE

    def operation_statuses(self) -> dict[str, str]:
        """Return per-operation readiness for selector routing and preflight."""
        if not self._client.is_available():
            return {
                "text_to_video": "unavailable",
                "image_to_video": "unavailable",
            }

        _, missing_t2v = self._client.check_models(_REQUIRED_MODELS_T2V)
        _, missing_i2v = self._client.check_models(_REQUIRED_MODELS_I2V)
        h3_ready = any(
            not self._client.check_models(spec["required_models"])[1]
            for spec in _H3_FAMILIES.values()
        )
        return {
            "text_to_video": "available" if (not missing_t2v or h3_ready) else "degraded",
            "image_to_video": "available" if (not missing_i2v or h3_ready) else "degraded",
        }

    def is_operation_available(self, operation: str) -> bool:
        if operation not in {"text_to_video", "image_to_video"}:
            return False
        return self.operation_statuses().get(operation) == "available"

    def get_info(self) -> dict[str, Any]:
        info = super().get_info()
        info["operation_statuses"] = self.operation_statuses()
        info["resource_profiles"] = _RESOURCE_PROFILES
        info["setup_offer"] = self.setup_offer
        info["bundled_model_stacks"] = {
            "text_to_video": BUNDLED_MODEL_STACKS["wan22-t2v-4step"],
            "image_to_video": BUNDLED_MODEL_STACKS["wan22-i2v-4step"],
            "minimax_h3_local_gguf": BUNDLED_MODEL_STACKS["minimax-h3-fl2va-hyperflow-flash-gguf"],
            "minimax_h3_ref2va_gguf": BUNDLED_MODEL_STACKS["minimax-h3-ref2va-gguf"],
        }
        info["resource_profile_note"] = (
            "The top-level resource_profile is a ComfyUI provider floor, not a "
            "promise that every workflow fits 8GB VRAM. Bundled WAN 2.2 14B FP8 "
            "workflows recommend 16GB VRAM; custom low-VRAM workflows can target "
            "8GB-12GB depending on model, quantization, resolution, and frame count."
        )
        info["execution_modes"] = {
            "wan2.2": {
                "hosted": False,
                "network_required": False,
                "cost": "local compute",
            },
            "minimax_h3_local": {
                "hosted": False,
                "network_required": False,
                "cost": "local compute",
            },
            "minimax_h3_local_gguf": {
                "hosted": False,
                "network_required": False,
                "cost": "local compute",
                "fps": 24,
                "native_audio": True,
            },
            "gemini_omni_flash": {
                "hosted": True,
                "network_required": True,
                "billing": "ComfyUI Partner Node credits",
            },
            "seedance_2.5": {
                "hosted": True,
                "network_required": True,
                "billing": "ComfyUI Partner Node credits",
            },
            "minimax_h3_api": {
                "hosted": True,
                "network_required": True,
                "billing": "ComfyUI Partner Node credits",
            },
        }
        return info

    def estimate_cost(self, inputs: dict[str, Any]) -> float:
        family = str(inputs.get("model_family", "wan2.2"))
        duration = float(inputs.get("duration", 5))
        if family == "gemini_omni_flash":
            return round(0.146 * duration, 4)
        if family == "seedance_2.5":
            rate = 0.1483 if inputs.get("resolution", "720p") == "480p" else 0.3333
            return round(rate * duration, 4)
        if family == "minimax_h3_api":
            rate = 0.1287 if inputs.get("resolution", "768P") == "768P" else 0.1859
            return round(rate * duration, 4)
        return 0.0

    def estimate_runtime(self, inputs: dict[str, Any]) -> float:
        operation = inputs.get("operation", "text_to_video")
        if str(inputs.get("model_family")) in _H3_FAMILIES:
            # 4-8 steps of a 14B-class denoiser plus the 27GB text encoder on
            # a local GPU. HyperFlow Flash at 1344x768x124 measured ~13 min for
            # 6 steps; reference conditioning keeps tokens in every step.
            return 1200.0
        if operation == "image_to_video":
            return 210.0  # ~3.5 min
        return 240.0  # ~4 min

    def execute(self, inputs: dict[str, Any]) -> ToolResult:
        custom_workflow = bool(
            inputs.get("workflow_json") or inputs.get("workflow_path")
        )
        model_family = str(inputs.get("model_family", "wan2.2"))
        partner_nodes = {
            "gemini_omni_flash": "GeminiVideoOmni",
            "seedance_2.5": "ByteDance2TextToVideoNode",
            "minimax_h3_api": "MinimaxHailuo03TextToVideoNode",
        }
        if model_family == "ltx_2.5_local" and not custom_workflow:
            return ToolResult(
                success=False,
                error="LTX-2.5 local requires an installed model stack and an exported ComfyUI API workflow via workflow_path/workflow_json plus output_node. No older LTX or WAN fallback is performed.",
                data={"model": "LTX-2.5", "setup_required": True},
            )
        if model_family == "minimax_h3_local" and not custom_workflow:
            return ToolResult(
                success=False,
                data={
                    "provider": "comfyui",
                    "model": "MiniMax-H3",
                    "workflow_template": "https://github.com/Comfy-Org/workflow_templates/blob/main/templates/video_minimax_h3_t2v.json",
                    "model_stack": BUNDLED_MODEL_STACKS["minimax-h3-local"],
                },
                error=(
                    "minimax_h3_local requires the official MiniMax H3 ComfyUI workflow "
                    "exported in API format via workflow_json/workflow_path plus output_node."
                ),
            )
        if (
            model_family in partner_nodes
            and inputs.get("operation", "text_to_video") != "text_to_video"
        ):
            return ToolResult(
                success=False,
                error=(
                    f"Built-in {model_family} Partner Node execution currently supports "
                    "text_to_video; use an official ComfyUI custom workflow for other modes."
                ),
            )
        if custom_workflow and not inputs.get("output_node"):
            return ToolResult(
                success=False,
                error=(
                    "Custom ComfyUI workflows require output_node so OpenMontage "
                    "knows which ComfyUI node to download artifacts from."
                ),
            )

        if not self._client.is_available():
            return ToolResult(
                success=False,
                error=self._client.unavailable_reason(),
            )

        operation = inputs.get("operation", "text_to_video")

        if not custom_workflow and model_family == "wan2.2":
            required = (
                _REQUIRED_MODELS_I2V
                if operation == "image_to_video"
                else _REQUIRED_MODELS_T2V
            )
            _, missing = self._client.check_models(required)
            if missing:
                workflow_key = (
                    "wan22-i2v-4step"
                    if operation == "image_to_video"
                    else "wan22-t2v-4step"
                )
                return ToolResult(
                    success=False,
                    data=missing_models_payload(
                        missing,
                        workflow_key=workflow_key,
                        workflow_name=f"{workflow_key}.json",
                        operation=operation,
                    ),
                    error=(
                        f"ComfyUI server is running but missing models for {operation}: "
                        f"{', '.join(missing)}.\n"
                        f"See data.missing_models for destination hints and download URLs."
                    ),
                )

        if not custom_workflow and model_family in _H3_FAMILIES:
            spec = _H3_FAMILIES[model_family]
            _, missing = self._client.check_models(spec["required_models"])
            if missing:
                return ToolResult(
                    success=False,
                    data=missing_models_payload(
                        missing,
                        workflow_key=spec["workflow_key"],
                        workflow_name=spec["workflow"],
                        operation=operation,
                    ),
                    error=(
                        f"ComfyUI server is running but missing MiniMax H3 GGUF models "
                        f"for {model_family}: {', '.join(missing)}.\n"
                        f"See data.missing_models for destination hints and download URLs."
                    ),
                )
        start = time.time()
        seed = inputs.get("seed")
        if seed is None:
            seed = ComfyUIClient.random_seed()
        output_path = Path(
            inputs.get("output_path", f"comfyui_video_{operation}_{seed}.mp4")
        )
        # Optional in-process hook used by external studios to stream step progress.
        self._progress_callback = inputs.get("_progress_callback")

        try:
            if custom_workflow:
                workflow = self._load_custom_workflow(inputs)
                output_node = str(inputs["output_node"])
            elif model_family in partner_nodes:
                node_class = partner_nodes[model_family]
                if not self._client.has_node(node_class):
                    raise ComfyUIError(
                        f"ComfyUI server does not expose {node_class}; update ComfyUI "
                        "and enable Partner Nodes. These are hosted API nodes, not offline models."
                    )
                workflow, output_node = self._build_partner_t2v(
                    inputs, seed, output_path, model_family
                )
            elif model_family in _H3_FAMILIES:
                workflow, output_node = self._build_minimax_h3_local(
                    inputs, seed, output_path, model_family
                )
            elif operation == "image_to_video":
                workflow, output_node = self._build_i2v(inputs, seed, output_path)
            else:
                workflow, output_node = self._build_t2v(inputs, seed, output_path)

            provenance = self._workflow_provenance(
                inputs, custom_workflow, output_node, operation, workflow, model_family
            )
            paths = self._client.generate(
                workflow,
                output_node=output_node,
                dest=output_path,
                timeout=inputs.get("timeout_seconds", 3600),
                interval=10,
                resume_prompt_id=inputs.get("resume_prompt_id"),
                on_progress=self._log_progress,
                **({"on_submitted": inputs["_submitted_callback"]}
                   if callable(inputs.get("_submitted_callback")) else {}),
            )

        except ComfyUIError as exc:
            data = {"prompt_id": exc.prompt_id} if exc.prompt_id else {}
            if exc.prompt_id:
                error_msg = (
                    f"{exc}\n\nThe client did not request cancellation. The backend "
                    f"job state is unknown; a server crash can lose its queue and history. "
                    f"To recover a prompt that still exists without resubmitting, call "
                    f"execute() again with resume_prompt_id={exc.prompt_id!r} "
                    f"(and a longer timeout_seconds if it needs more time), or poll "
                    f"GET {{COMFYUI_SERVER_URL}}/history/{exc.prompt_id} directly."
                )
            else:
                error_msg = str(exc)
            return ToolResult(success=False, error=error_msg, data=data)
        except Exception as exc:
            return ToolResult(
                success=False, error=f"ComfyUI video generation failed: {exc}"
            )

        model_name = self._model_name(inputs, custom_workflow)
        partner_execution = model_family in partner_nodes and not custom_workflow
        result_data: dict[str, Any] = {
            "provider": "comfyui",
            "model": model_name,
            "prompt": inputs["prompt"],
            "operation": operation,
            "output": str(paths[0]),
            "format": "mp4",
            "workflow_provenance": provenance,
            "hosted": partner_execution,
            "network_required": partner_execution,
        }
        if partner_execution:
            result_data.update(
                {
                    "duration_seconds": int(inputs.get("duration", 5)),
                    "fps": 24,
                    "aspect_ratio": inputs.get("aspect_ratio", "16:9"),
                    "resolution": inputs.get("resolution", "720p"),
                    "billing": "ComfyUI Partner Node credits",
                }
            )
        else:
            if model_family in _H3_FAMILIES:
                width = _snap32(inputs.get("width", 1344))
                height = _snap32(inputs.get("height", 768))
                num_frames = _h3_length(inputs)
                fps = _H3_FPS
            else:
                width = inputs.get("width", 832 if operation == "text_to_video" else 640)
                height = inputs.get("height", 480 if operation == "text_to_video" else 640)
                num_frames = inputs.get("num_frames", 81)
                fps = 16
            result_data.update(
                {
                    "width": width,
                    "height": height,
                    "num_frames": num_frames,
                    "fps": fps,
                    "duration_seconds": round(num_frames / fps, 2),
                }
            )
        wall = round(time.time() - start, 3)
        comfy_timing = dict(getattr(self._client, "last_timing", None) or {})
        exec_s = comfy_timing.get("comfy_prompt_exec_s")
        overhead = wall
        if isinstance(exec_s, (int, float)):
            overhead = round(max(0.0, wall - float(exec_s)), 3)
        result_data["timing"] = {
            **comfy_timing,
            "client_overhead_s": overhead,
            "wall_s": wall,
        }


        result_data.update(self._probe_media(paths[0]))
        return ToolResult(
            success=True,
            data=result_data,
            artifacts=[str(p) for p in paths],
            cost_usd=self.estimate_cost(inputs),
            duration_seconds=round(time.time() - start, 2),
            seed=seed,
            model=model_name,
        )

    # ------------------------------------------------------------------
    # Workflow builders
    # ------------------------------------------------------------------

    def _build_t2v(
        self, inputs: dict[str, Any], seed: int, output_path: Path
    ) -> tuple[dict, str]:
        width = inputs.get("width", 832)
        height = inputs.get("height", 480)
        num_frames = inputs.get("num_frames", 81)

        workflow = ComfyUIClient.load_workflow(_WORKFLOWS / "wan22-t2v-4step.json")
        workflow = ComfyUIClient.patch_workflow(
            workflow,
            {
                "2": {"text": inputs["prompt"]},
                # `length` is the frame count, `batch_size` is how many separate
                # clips to make. Node 11 used to be an EmptyLatentImage with
                # batch_size=num_frames, which asks for 81 unrelated images
                # rather than one 81-frame video: the mp4 has the right frame
                # count and duration and passes ffprobe, but strobes. WAN 2.2
                # needs a temporal video latent, as ComfyUI's own
                # video_wan2_2_14B_t2v template uses.
                "11": {
                    "width": width,
                    "height": height,
                    "length": num_frames,
                    "batch_size": 1,
                },
                "12": {"noise_seed": seed},
                "16": {"filename_prefix": output_path.stem},
            },
        )
        return workflow, _T2V_OUTPUT_NODE

    def _build_i2v(
        self, inputs: dict[str, Any], seed: int, output_path: Path
    ) -> tuple[dict, str]:
        width = inputs.get("width", 640)
        height = inputs.get("height", 640)
        num_frames = inputs.get("num_frames", 81)

        # Resolve reference image
        ref_path = inputs.get("reference_image_path")
        ref_url = inputs.get("reference_image_url")

        if ref_url and not ref_path:
            # Download to a temp location
            resp = requests.get(ref_url, timeout=60)
            resp.raise_for_status()
            ref_path = str(output_path.with_suffix(".ref.png"))
            Path(ref_path).parent.mkdir(parents=True, exist_ok=True)
            Path(ref_path).write_bytes(resp.content)

        if not ref_path:
            raise ComfyUIError(
                "image_to_video requires reference_image_path or reference_image_url"
            )

        # Upload to ComfyUI
        upload_name = f"om_{output_path.stem}.png"
        server_name = self._client.upload_image(Path(ref_path), upload_name)

        workflow = ComfyUIClient.load_workflow(_WORKFLOWS / "wan22-i2v-4step.json")
        workflow = ComfyUIClient.patch_workflow(
            workflow,
            {
                "93": {"text": inputs["prompt"]},
                "97": {"image": server_name},
                "98": {"width": width, "height": height, "length": num_frames},
                "86": {"noise_seed": seed},
                "108": {"filename_prefix": output_path.stem},
            },
        )
        return workflow, _I2V_OUTPUT_NODE

    def _build_minimax_h3_local(
        self,
        inputs: dict[str, Any],
        seed: int,
        output_path: Path,
        model_family: str = "minimax_h3_local_gguf",
    ) -> tuple[dict, str]:
        """Bundled MiniMax H3 GGUF workflows with native stereo audio.

        Mirrors ComfyUI's official ``video_minimax_h3_t2v`` / ``..._r2v`` graphs,
        with the denoiser loaded through ComfyUI-GGUF. ``fl2va`` accepts text
        plus zero, one or two anchor frames (text_to_video, or image_to_video
        via ``first_frame``); ``ref2va`` conditions on reference images held
        through every sampling step and requires at least one.
        """
        spec = _H3_FAMILIES[model_family]
        width = _snap32(inputs.get("width", 1344))
        height = _snap32(inputs.get("height", 768))
        length = _h3_length(inputs)
        steps = int(inputs.get("steps") or spec.get("default_steps", 20))
        if "min_steps" in spec or "max_steps" in spec:
            steps = max(int(spec.get("min_steps", 1)), min(steps, int(spec.get("max_steps", steps))))

        workflow = ComfyUIClient.load_workflow(_WORKFLOWS / spec["workflow"])
        workflow = ComfyUIClient.patch_workflow(
            workflow,
            {
                "5": {
                    "prompt": inputs["prompt"],
                    "width": width,
                    "height": height,
                    "length": length,
                },
                "8": {"steps": steps},
                "9": {"noise_seed": seed},
                "14": {"filename_prefix": output_path.stem},
            },
        )

        if not bool(inputs.get("generate_audio", True)):
            # Drop the audio decode + mux so the clip is silent.
            del workflow["12"]
            workflow["13"]["inputs"].pop("audio", None)

        ref_path = inputs.get("reference_image_path")
        ref_url = inputs.get("reference_image_url")
        references = inputs.get("reference_image_paths") or []
        if not isinstance(references, list) or len(references) > 9:
            raise ComfyUIError("H3 accepts at most nine reference images.")
        if references:
            if not spec["requires_reference"]:
                raise ComfyUIError("Multiple identity references require the ref2va workflow.")
            ref_path = references[0]
        needs_reference = spec["requires_reference"] or (
            inputs.get("operation", "text_to_video") == "image_to_video"
        )
        if needs_reference:
            if ref_url and not ref_path:
                resp = requests.get(ref_url, timeout=60)
                resp.raise_for_status()
                ref_path = str(output_path.with_suffix(".ref.png"))
                Path(ref_path).parent.mkdir(parents=True, exist_ok=True)
                Path(ref_path).write_bytes(resp.content)
            if not ref_path:
                raise ComfyUIError(
                    f"{model_family} requires reference_image_path or "
                    f"reference_image_url."
                )
            server_name = self._client.upload_image(
                Path(ref_path), f"om_{output_path.stem}.png"
            )
            workflow["15"] = {
                "class_type": "LoadImage",
                "inputs": {"image": server_name},
            }
            if spec["requires_reference"]:
                workflow["5"]["inputs"]["ref_images.ref_image_0"] = ["15", 0]
            else:
                workflow["5"]["inputs"]["first_frame"] = ["15", 0]
        for index, path in enumerate(references[1:], start=1):
            node_id = str(15 + index)
            name = self._client.upload_image(Path(path), f"om_{output_path.stem}_{index}.png")
            workflow[node_id] = {"class_type": "LoadImage", "inputs": {"image": name}}
            workflow["5"]["inputs"][f"ref_images.ref_image_{index}"] = [node_id, 0]
        last_frame = inputs.get("last_frame_path")
        if last_frame:
            if spec["requires_reference"]:
                raise ComfyUIError("Last-frame anchors require the fl2va workflow.")
            name = self._client.upload_image(Path(last_frame), f"om_{output_path.stem}_last.png")
            workflow["25"] = {"class_type": "LoadImage", "inputs": {"image": name}}
            workflow["5"]["inputs"]["last_frame"] = ["25", 0]

        return workflow, spec["output_node"]

    @staticmethod
    def _probe_media(path: Path) -> dict[str, Any]:
        """Measure the downloaded clip instead of trusting the request.

        Custom workflows set their own size, frame count and frame rate, so
        the request values (WAN defaults when omitted) can be wrong. When
        ffprobe cannot read the file, the request values are kept and the
        result is flagged so callers know they were not measured.
        """
        probed = probe_output(path) if path.is_file() else {}
        width = probed.get("video_width")
        height = probed.get("video_height")
        fps = probed.get("video_fps")
        duration = probed.get("duration_seconds")
        if not (width and height and fps and duration):
            warning = (
                f"Could not probe {path} with ffprobe; the reported media "
                "metadata comes from the request, not the output file."
            )
            print(f"[comfyui_video] {warning}")
            return {"metadata_source": "requested", "metadata_warning": warning}
        return {
            "width": width,
            "height": height,
            "fps": fps,
            "num_frames": probed.get("video_num_frames") or round(duration * fps),
            "duration_seconds": duration,
            "metadata_source": "ffprobe",
        }

    @staticmethod
    def _load_custom_workflow(inputs: dict[str, Any]) -> dict:
        if inputs.get("workflow_json"):
            return json.loads(inputs["workflow_json"])
        return ComfyUIClient.load_workflow(Path(inputs["workflow_path"]))

    @staticmethod
    def _model_name(inputs: dict[str, Any], custom_workflow: bool) -> str:
        if not custom_workflow:
            family = str(inputs.get("model_family", "wan2.2"))
            if family in _H3_FAMILIES:
                return _H3_FAMILIES[family]["model_name"]
            return {
                "wan2.2": "wan2.2-14b-fp8-4step",
                "gemini_omni_flash": "gemini-omni-flash-preview (ComfyUI Partner Node)",
                "seedance_2.5": "Seedance 2.5 (ComfyUI Partner Node)",
                "minimax_h3_api": "MiniMax-H3 (ComfyUI Partner Node)",
            }.get(family, "custom-comfyui-model")
        if str(inputs.get("model_family")) == "ltx_2.5_local":
            return inputs.get("workflow_model") or "LTX-2.5 (local ComfyUI workflow)"
        if str(inputs.get("model_family")) == "minimax_h3_local":
            return inputs.get("workflow_model") or "MiniMax-H3 (local ComfyUI workflow)"
        return (
            inputs.get("workflow_model")
            or inputs.get("model")
            or inputs.get("workflow_name")
            or "custom-comfyui-workflow"
        )

    @staticmethod
    def _workflow_provenance(
        inputs: dict[str, Any],
        custom_workflow: bool,
        output_node: str,
        operation: str,
        workflow: dict[str, Any],
        model_family: str,
    ) -> dict[str, Any]:
        partner_nodes = {
            "gemini_omni_flash": "GeminiVideoOmni",
            "seedance_2.5": "ByteDance2TextToVideoNode",
            "minimax_h3_api": "MinimaxHailuo03TextToVideoNode",
        }
        if not custom_workflow and model_family in partner_nodes:
            return {
                "source": "comfyui_partner_node",
                "node_class": partner_nodes[model_family],
                "hosted": True,
                "network_required": True,
                "billing": "ComfyUI Partner Node credits",
                "workflow_hash_sha256": workflow_hash(workflow),
                "output_node": output_node,
            }
        if not custom_workflow and model_family in _H3_FAMILIES:
            spec = _H3_FAMILIES[model_family]
            return {
                "source": "bundled",
                "workflow": spec["workflow"],
                "model_family": model_family,
                "workflow_hash_sha256": workflow_hash(workflow),
                "model_stack": model_stack(spec["workflow_key"], inputs),
                "output_node": output_node,
            }
        if not custom_workflow:
            workflow_key = (
                "wan22-i2v-4step"
                if operation == "image_to_video"
                else "wan22-t2v-4step"
            )
            return {
                "source": "bundled",
                "workflow": (
                    "wan22-i2v-4step.json"
                    if operation == "image_to_video"
                    else "wan22-t2v-4step.json"
                ),
                "workflow_hash_sha256": workflow_hash(workflow),
                "model_stack": model_stack(workflow_key, inputs),
                "output_node": output_node,
            }
        local_h3 = model_family == "minimax_h3_local"
        return {
            "source": "user_supplied",
            "workflow_name": inputs.get("workflow_name"),
            "workflow_path": inputs.get("workflow_path"),
            "model": inputs.get("workflow_model") or inputs.get("model"),
            "workflow_hash_sha256": workflow_hash(workflow),
            "model_stack": (
                BUNDLED_MODEL_STACKS["minimax-h3-local"]
                if local_h3 and not inputs.get("workflow_model_stack")
                else model_stack(None, inputs)
            ),
            "model_stack_source": (
                "caller_supplied"
                if inputs.get("workflow_model_stack")
                else "official_minimax_h3_stack"
                if local_h3
                else "unknown_custom_workflow"
            ),
            "output_node": output_node,
        }

    @staticmethod
    def _build_partner_t2v(
        inputs: dict[str, Any], seed: int, output_path: Path, model_family: str
    ) -> tuple[dict[str, Any], str]:
        duration = int(inputs.get("duration", 5))
        ratio = inputs.get("aspect_ratio", "16:9")
        resolution = inputs.get("resolution", "720p")
        if model_family == "gemini_omni_flash":
            node_class = "GeminiVideoOmni"
            model = {
                "model": "Omni Flash",
                "prompt": (
                    f"{inputs['prompt']}\nGenerate a {duration}-second {ratio} video."
                ),
                "temperature": 1.0,
                "top_p": 0.95,
            }
        elif model_family == "seedance_2.5":
            node_class = "ByteDance2TextToVideoNode"
            model = {
                "model": "Seedance 2.5",
                "prompt": inputs["prompt"],
                "resolution": resolution if resolution in {"480p", "720p"} else "720p",
                "ratio": ratio,
                "duration": duration,
                "generate_audio": bool(inputs.get("generate_audio", True)),
            }
        else:
            node_class = "MinimaxHailuo03TextToVideoNode"
            model = {
                "model": "MiniMax H3",
                "prompt": inputs["prompt"],
                "resolution": "768P"
                if resolution not in {"768P", "2K"}
                else resolution,
                "ratio": ratio,
                "duration": duration,
            }
        workflow = {
            "1": {
                "class_type": node_class,
                "inputs": {"model": model, "seed": seed, "watermark": False},
            },
            "2": {
                "class_type": "SaveVideo",
                "inputs": {
                    "video": ["1", 0],
                    "filename_prefix": f"video/{output_path.stem}",
                    "format": "auto",
                    "codec": {"codec": "auto"},
                },
            },
        }
        if model_family == "gemini_omni_flash":
            workflow["1"]["inputs"].pop("watermark", None)
        return workflow, "2"
