# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

"""
Vambery AI Agent Configuration.

Reads Vambery AI Agent configuration from Superset's config (superset_config.py).
Configuration is stored under the AI_ASSISTANT key.

Supported providers: azure_openai, openai, vllm, ollama

Example superset_config.py entry:
    AI_ASSISTANT = {
        "provider": "azure_openai",  # or "openai", "vllm" or "ollama"
        "azure_openai": {
            "api_key": "your-api-key",
            "api_version": "2025-03-01-preview",
            "azure_endpoint": "https://your-resource.openai.azure.com/",
            "deployment_name": "gpt-52",
        },
        # Any OpenAI-compatible server: vLLM, SGLang, llama-swap in front of them
        "vllm": {
            "base_url": "http://your-vllm-host:8000/v1",
            "model": "Qwen/Qwen3.8-27B-FP8",
            "api_key": "",  # only if the server requires one
        },
        "ollama": {
            "base_url": "http://localhost:11434",
            "model": "llama3.1",
        },
        # Replace the entire built-in system prompt (use with caution):
        # "system_prompt_override": "You are a custom SQL assistant...",
        # Append extra instructions after the system prompt:
        "system_prompt_extra": "",
        "max_tool_rounds": 10,
        "max_sample_rows": 20,
        # Planner settings (plan→execute→check→replan loop)
        "enable_planner": True,      # Set False to revert to simple tool-calling loop
        "planner_max_steps": 25,     # Upper bound on plan steps (configurable, no hard limit)
        "planner_max_retries_per_step": 3,  # Retries before marking a step as error
    }
"""

from __future__ import annotations

import logging
import os
from typing import Any

from flask import current_app

logger = logging.getLogger(__name__)

# Environment variable mapping for Docker / .env based deployments.
# These are used as fallback when AI_ASSISTANT is not set in superset_config.py.
ENV_MAPPING: dict[str, str] = {
    "provider": "AI_PROVIDER",
    "system_prompt_override": "AI_SYSTEM_PROMPT_OVERRIDE",
    "system_prompt_extra": "AI_SYSTEM_PROMPT_EXTRA",
    "max_tool_rounds": "AI_MAX_TOOL_ROUNDS",
    "max_sample_rows": "AI_MAX_SAMPLE_ROWS",
    "enable_planner": "AI_ENABLE_PLANNER",
    "planner_max_steps": "AI_PLANNER_MAX_STEPS",
    "planner_max_retries_per_step": "AI_PLANNER_MAX_RETRIES_PER_STEP",
}

AZURE_ENV_MAPPING: dict[str, str] = {
    "api_key": "AZURE_OPENAI_API_KEY",
    "api_version": "AZURE_OPENAI_API_VERSION",
    "azure_endpoint": "AZURE_OPENAI_ENDPOINT",
    "deployment_name": "AZURE_OPENAI_DEPLOYMENT",
    # Optional: force a reasoning effort ("none", "low", ...). Unset, Vambery
    # sends none and switches to "none" only for models that require it.
    "reasoning_effort": "AZURE_OPENAI_REASONING_EFFORT",
    # Optional comma-separated allow-list for the model picker. Unset, the
    # resource's chat-capable deployments are discovered.
    "deployments": "AZURE_OPENAI_DEPLOYMENTS",
}

VLLM_ENV_MAPPING: dict[str, str] = {
    "base_url": "VLLM_BASE_URL",
    "model": "VLLM_MODEL",
    "api_key": "VLLM_API_KEY",
    # Optional comma-separated allow-list for the model picker. Unset, the
    # server's /v1/models are offered (OCR and embedding models left out).
    "models": "VLLM_MODELS",
    # "on" lets reasoning models think during tool-calling steps; planning,
    # checking and the summary always run without thinking. Default "off".
    "thinking": "VLLM_THINKING",
}

OLLAMA_ENV_MAPPING: dict[str, str] = {
    "base_url": "OLLAMA_BASE_URL",
    "model": "OLLAMA_MODEL",
}

# Default configuration values
DEFAULTS: dict[str, Any] = {
    "provider": "azure_openai",
    "azure_openai": {
        "api_key": "",
        "api_version": "2025-03-01-preview",
        "azure_endpoint": "",
        "deployment_name": "gpt-52",
    },
    "vllm": {
        "base_url": "",
        "model": "",
        "api_key": "",
    },
    "ollama": {
        "base_url": "http://localhost:11434",
        "model": "llama3.1",
    },
    "system_prompt_override": "",
    "system_prompt_extra": "",
    "max_tool_rounds": 50,
    "max_sample_rows": 20,
    "enable_planner": True,
    "planner_max_steps": 25,
    "planner_max_retries_per_step": 3,
}


def _read_provider_env(
    mapping: dict[str, str],
) -> dict[str, str]:
    """Read provider-specific env vars into a config dict."""
    config: dict[str, str] = {}
    for config_key, env_var in mapping.items():
        val = os.environ.get(env_var)
        if val is not None:
            config[config_key] = val
    return config


def _read_env_config() -> dict[str, Any]:
    """Build config from environment variables (Docker fallback)."""
    env_config: dict[str, Any] = {}

    for config_key, env_var in ENV_MAPPING.items():
        val = os.environ.get(env_var)
        if val is not None:
            if config_key in ("max_tool_rounds", "max_sample_rows",
                              "planner_max_steps", "planner_max_retries_per_step"):
                try:
                    env_config[config_key] = int(val)
                except ValueError:
                    logger.warning(
                        "Invalid integer for %s: %s", env_var, val
                    )
            elif config_key == "enable_planner":
                env_config[config_key] = val.lower() in ("1", "true", "yes")
            else:
                env_config[config_key] = val

    azure = _read_provider_env(AZURE_ENV_MAPPING)
    if azure:
        env_config["azure_openai"] = azure

    vllm = _read_provider_env(VLLM_ENV_MAPPING)
    if vllm:
        env_config["vllm"] = vllm

    ollama = _read_provider_env(OLLAMA_ENV_MAPPING)
    if ollama:
        env_config["ollama"] = ollama

    return env_config


def get_ai_config() -> dict[str, Any]:
    """Get the merged Vambery AI Agent configuration.

    Priority (highest to lowest):
    1. AI_ASSISTANT dict in superset_config.py
    2. Environment variables (AZURE_OPENAI_API_KEY, etc.)
    3. Built-in defaults
    """
    user_config = current_app.config.get("AI_ASSISTANT", {})

    # If no superset_config.py entry, fall back to environment variables
    if not user_config:
        user_config = _read_env_config()
        if user_config:
            logger.info("AI_ASSISTANT config loaded from environment variables")

    merged = {**DEFAULTS, **user_config}

    # Deep merge nested dicts (e.g. azure_openai)
    for key in DEFAULTS:
        if isinstance(DEFAULTS[key], dict) and key in user_config:
            merged[key] = {**DEFAULTS[key], **user_config[key]}

    return merged


def get_provider_config(provider: str | None = None) -> dict[str, Any]:
    """Get the configuration for the active LLM provider."""
    config = get_ai_config()
    provider = provider or config["provider"]
    provider_config = config.get(provider, {})

    if not provider_config:
        logger.warning("No configuration found for AI provider: %s", provider)

    return provider_config
