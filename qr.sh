#!/bin/bash
cd ~/copy-thread
eval "$(grep '^export TG_' start.sh)"
venv/bin/python qr_login_ascii.py
