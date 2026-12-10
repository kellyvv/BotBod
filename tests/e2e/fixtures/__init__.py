"""BotBod 端到端测试无害夹具包。"""

from tests.e2e.fixtures.safe_samples import (
    BBP_AUDIO_HEADER,
    BBPIX01_DEFAULT_CAPABILITIES,
    BBPIX01_HEADER,
    BBPIX01_MAGIC,
    build_bbpix01_pack,
    build_safe_audio_frame,
    generate_manifest_variants,
    inspect_bbpix01_pack,
    parse_bbp_audio_header,
)

__all__ = [
    "BBP_AUDIO_HEADER",
    "BBPIX01_DEFAULT_CAPABILITIES",
    "BBPIX01_HEADER",
    "BBPIX01_MAGIC",
    "build_bbpix01_pack",
    "build_safe_audio_frame",
    "generate_manifest_variants",
    "inspect_bbpix01_pack",
    "parse_bbp_audio_header",
]
