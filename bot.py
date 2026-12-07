"""Entry point: python3 bot.py [config.ini]"""
import logging
import os
import sys

from summarybot.app import App, load_config

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

cfg = load_config(sys.argv[1] if len(sys.argv) > 1 else "config.ini")
os.makedirs(os.path.dirname(cfg["db"]) or ".", exist_ok=True)
App(cfg).run()
