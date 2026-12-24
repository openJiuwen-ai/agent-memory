"""Validate revised image configuration, optionally perform one real SDK add."""

import argparse
import logging
import os
import re
import secrets
from pathlib import Path

import yaml

from jiuwen_memory.api import Credentials, Modality, Scope, assemble_runtime
from jiuwen_memory.config.config import Config
from jiuwen_memory.ingest.image_input import ImageAdmission
from jiuwen_memory.storage.bootstrap import register_backends
from jiuwen_memory.storage.kv import KvProducer
from jiuwen_memory.storage.media_revisions import MediaRevisionStore

logger = logging.getLogger("validate_image_document")


def validate_config(path):
    text = Path(path).read_text(encoding="utf-8")
    missing = sorted({name for name in re.findall(r"\$\{([A-Z_]+)\}", text) if not os.getenv(name)})
    if missing:
        raise ValueError("Missing environment variables: " + ", ".join(missing))
    settings = yaml.safe_load(text)
    settings = settings.get("memory_api", settings)

    def check_parameters(value):
        if isinstance(value, dict):
            if {"max_items", "max_edge"}.intersection(value):
                raise ValueError("Removed image parameters require migration")
            for child in value.values():
                check_parameters(child)
        elif isinstance(value, list):
            for child in value:
                check_parameters(child)

    routes = settings.get("normalizer", {}).get("default", {}).get("params", {}).get("routes", {})
    check_parameters(routes.get("image", {}))
    config = Config.from_yaml_str(yaml.safe_dump(settings))
    admission = ImageAdmission(**config.context().globals["image_ingest"])
    if not admission.imports.has_bindings:
        raise ValueError("image_ingest.local_media_roots must be configured")
    register_backends()
    context = config.context()
    constructor = context.lookup("constructor", "default")
    media_name = constructor.params.get("media_kv_store", "media")
    backend = KvProducer.build_named(media_name, context)
    try:
        MediaRevisionStore(backend, **constructor.params.get("media_limits", {}))
    finally:
        backend.close()
    return settings, config


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--image", help="Explicitly enable one real VLM/embedding write")
    parser.add_argument("--org", default="local")
    parser.add_argument("--user", default="developer")
    args = parser.parse_args()
    settings, config = validate_config(args.config)
    if not args.image:
        logger.info("Image configuration and admission bindings validated")
        return
    scope = Scope(org=args.org, user=args.user)
    selector = secrets.token_urlsafe(24)
    # A private SDK-only DEV identity; never modify an existing authenticator.
    if "security" in settings:
        raise ValueError("Use the configured SDK authenticator for this deployment")
    settings["security"] = {
        "default": {
            "target": "standard",
            "params": {
                "authenticator": {
                    "target": "dev",
                    "params": {
                        "identities": {
                            selector: {
                                "actor": {"org": scope.org, "user": scope.user},
                                "role": "user",
                            },
                        }
                    },
                }
            },
        }
    }
    config = Config.from_yaml_str(yaml.safe_dump(settings))
    runtime = assemble_runtime(config=config)
    try:
        security = runtime.authenticate(Credentials(api_key=selector))
        (unit,) = runtime.api.add(
            Path(args.image).resolve().as_uri(), scope, Modality.IMAGE, security=security
        )
        original = runtime.api.media_resources.image.original(
            unit.source_ref,
            scope,
            media_revision=unit.system_metadata["media_revision"],
            security=security,
        )
        if original != Path(args.image).read_bytes():
            raise RuntimeError("Original readback differs from the selected image")
        logger.info(
            "Image written and original verified: unit_id=%s revision=%s",
            unit.id,
            unit.system_metadata["media_revision"],
        )
    finally:
        runtime.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
