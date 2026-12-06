#!/usr/bin/env python3
"""CLI runner for R2 Photos Web Viewer.

Usage:
    python run_viewer.py [--host 0.0.0.0] [--port 8080] [--demo]
"""

import argparse
import logging
import sys
from pathlib import Path

import uvicorn


def main():
    parser = argparse.ArgumentParser(
        description="Run R2 Photos - Google Photos-like media viewer backed by Cloudflare R2"
    )
    parser.add_argument("--host", default="127.0.0.1", help="Host to bind (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="Port to bind (default: 8080)")
    parser.add_argument(
        "--reload", action="store_true", help="Enable auto-reload on code change (development)"
    )
    parser.add_argument(
        "--demo", action="store_true", help="Automatically generate demo library on startup if empty"
    )

    args = parser.parse_args()

    # Pre-generate demo data if requested or if DB has no photos
    if args.demo:
        from viewer.db import get_stats
        from viewer.demo_generator import generate_demo_library

        stats = get_stats()
        if stats.get("total_count", 0) == 0:
            print("📸 Generating initial demo photo library...")
            count = generate_demo_library()
            print(f"✨ Generated {count} demo photos.")

    print("=" * 60)
    print("🌟 R2 Photos - Google Photos style Web Viewer")
    print(f"🔗 Running at: http://{args.host}:{args.port}")
    print("=" * 60)

    uvicorn.run(
        "viewer.app:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        log_level="info",
    )


if __name__ == "__main__":
    main()
