#!/bin/sh
# read-only инвентаризация целевого сервера
echo "whoami=$(whoami)"
echo "hostname=$(hostname)"
echo "kernel=$(uname -r)"
echo "arch=$(uname -m)"
if [ -r /etc/os-release ]; then . /etc/os-release; echo "os=$PRETTY_NAME"; fi
if command -v python3 >/dev/null 2>&1; then echo "python=$(python3 -V 2>&1)"; else echo "python=none"; fi
if command -v git >/dev/null 2>&1; then echo "git=$(git --version)"; else echo "git=none"; fi
if command -v systemctl >/dev/null 2>&1; then echo "systemd=yes"; else echo "systemd=no"; fi
if sudo -n true 2>/dev/null; then echo "sudo_nopass=yes"; else echo "sudo_nopass=no"; fi
mem=$(awk 'NR==2{print $2}' /proc/meminfo 2>/dev/null)
echo "mem_kb=${mem:-0}"
echo "disk=$(df -h / | awk 'NR==2{print $2" used "$3" avail "$4}')"
echo "listen80=$(ss -ltnH 2>/dev/null | grep -c ':80 ')"
echo "listen443=$(ss -ltnH 2>/dev/null | grep -c ':443 ')"
echo "listen8443=$(ss -ltnH 2>/dev/null | grep -c ':8443 ')"
if command -v ufw >/dev/null 2>&1; then echo "ufw=$(ufw status 2>/dev/null | head -1)"; else echo "ufw=none"; fi
if command -v nginx >/dev/null 2>&1; then echo "nginx=yes"; else echo "nginx=no"; fi
if command -v caddy >/dev/null 2>&1; then echo "caddy=yes"; else echo "caddy=no"; fi
