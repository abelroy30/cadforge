import urllib.request
import json

state = json.loads(urllib.request.urlopen("http://localhost:8787/api/state").read())
print("Configured Rewards in Studio:")
for r in state.get("rewards", []):
    print(f"  ID: {r.get('id')} | Name: {r.get('name')} | Kind: {r.get('kind')} | Weight: {r.get('weight')} | Enabled: {r.get('enabled')}")
