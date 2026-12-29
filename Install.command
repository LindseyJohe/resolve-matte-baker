#!/bin/zsh
# Copy only the two menu scripts. Never launch or connect to Resolve.
set -eu
source_dir="${0:A:h}"
target_dir="$HOME/Library/Application Support/Blackmagic Design/DaVinci Resolve/Fusion/Scripts/Utility"
scripts=(DepthBatch.py BakeMatte.py)
for tool in ffmpeg ffprobe; do
  if [[ ! -x "$HOME/.local/bin/$tool" && ! -x "/opt/homebrew/bin/$tool" && ! -x "/usr/local/bin/$tool" ]] && ! command -v "$tool" >/dev/null; then
    print -u2 "缺少 $tool，尚未安装脚本。"
    exit 1
  fi
done
# Detect conflicts in both entries before copying either one.
for script in "${scripts[@]}"; do
  file="$source_dir/$script"
  target="$target_dir/$script"
  [[ -f "$file" ]] || { print -u2 "请将 $script 与 Install.command 放在同一目录。"; exit 1; }
  if [[ -e "$target" || -L "$target" ]]; then
    if [[ ! -L "$target" && -f "$target" ]] && cmp -s "$file" "$target"; then
      print "$script 相同版本已安装。"
    else
      print -u2 "已有同名文件，未覆盖。请先手动备份并移走 $target"
      exit 1
    fi
  fi
done
mkdir -p "$target_dir"
for script in "${scripts[@]}"; do
  target="$target_dir/$script"
  if [[ ! -e "$target" ]]; then
    cp -n "$source_dir/$script" "$target"
    cmp -s "$source_dir/$script" "$target" || { print -u2 "复制校验未通过 $target"; exit 1; }
  fi
done
print "重启 Resolve Studio 后打开 工作区 → 脚本。"
print "BakeMatte 用于调色页已接好 Alpha Output 的遮罩。DepthBatch 用于批量生成默认深度图。"
print "脚本目录 $target_dir"
