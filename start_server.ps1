$env:CADFORGE_PYTHON = "c:\Users\terminator\Desktop\Projects\CAD_AI\.venv\Scripts\python.exe"
$env:CADFORGE_TRAINER = "c:\Users\terminator\Desktop\Projects\CAD_AI\.venv\Scripts\python.exe ml\train_vision.py"
$env:CADFORGE_VISION = "c:\Users\terminator\Desktop\Projects\CAD_AI\.venv\Scripts\python.exe ml\predict.py"
Remove-Item env:CUDA_VISIBLE_DEVICES -ErrorAction SilentlyContinue
target\release\cadforge.exe --port 8787
