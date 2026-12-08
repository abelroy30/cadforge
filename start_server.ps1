# Start the studio with the SFT trainer wired in. For the reward-scored loop,
# set CADFORGE_MODE to "grpo" (the trainer's default) instead.
# The trainer command is relative, so pin the working directory to the repo
# root first: run from anywhere else and `ml\train_grpo.py` would not resolve.
Set-Location $PSScriptRoot
$env:CADFORGE_MODE = "sft"
$env:CADFORGE_TRAINER = "python ml\train_grpo.py"
$env:CADFORGE_VISION = "python ml\predict.py"
Remove-Item env:CUDA_VISIBLE_DEVICES -ErrorAction SilentlyRemove
target\release\cadforge.exe --port 8787