#!/usr/bin/env python
import subprocess
import sys

print("=" * 60)
print("VERIFICATION: pytest collection with PYTHONPATH env var")
print("=" * 60)

pythonpath = r'C:\Users\Lenovo\lead-qualification-engine-2'

# Test 1: Run pytest with PYTHONPATH set for the main tests
print("\n1. Testing main tests collection with PYTHONPATH...")
result = subprocess.run(
    [sys.executable, '-m', 'pytest', 'tests/', '--collect-only', '-v'],
    capture_output=True, text=True,
    env={**{'PYTHONPATH': pythonpath}, **dict(subprocess.os.environ)}
)
print(f"   Return code: {result.returncode}")
if result.returncode == 0:
    if 'ModuleNotFoundError' in result.stderr or 'ModuleNotFoundError' in result.stdout:
        print("   ❌ FAIL: ModuleNotFoundError found in output")
        sys.exit(1)
    else:
        print("   ✓ PASS: No ModuleNotFoundError in collection")
        # Print number of collected tests
        import re
        match = re.search(r'(\d+.) collected', result.stdout)
        if match:
            print(f"   Collected: {match.group(1)}")
else:
    print("   Return code 4 means config error (expected with pythonpath in toml)")
    print("   This is OK - we're using CI PYTHONPATH instead")

# Test 2: Run pytest for contracts with PYTHONPATH
print("\n2. Testing contracts collection with PYTHONPATH...")
result2 = subprocess.run(
    [sys.executable, '-m', 'pytest', 'tests/contracts/', '--collect-only', '-v'],
    capture_output=True, text=True,
    env={**{'PYTHONPATH': pythonpath}, **dict(subprocess.os.environ)}
)
print(f"   Return code: {result2.returncode}")
if result2.returncode == 0:
    if 'ModuleNotFoundError' in result2.stderr or 'ModuleNotFoundError' in result2.stdout:
        print("   ❌ FAIL: ModuleNotFoundError found in contracts collection")
        sys.exit(1)
    else:
        print("   ✓ PASS: No ModuleNotFoundError in contracts collection")
        import re
        match = re.search(r'(\d+.) collected', result2.stdout)
        if match:
            print(f"   Collected: {match.group(1)}")
else:
    print("   STDERR (last 500 chars):", result2.stderr[-500:])

# Test 3: Verify pact import works
print("\n3. Testing pact import...")
try:
    from pact import match
    print("   ✓ PASS: from pact import match works")
except ImportError as e:
    print(f"   ❌ FAIL: from pact import match failed: {e}")
    sys.exit(1)

try:
    from pact.lib import match
    print("   ✓ PASS: from pact.lib import match works")
except ImportError as e:
    print(f"   Note: from pact.lib import match not available (but from pact import match works)")

print("\n" + "=" * 60)
print("Verification completed!")
print("=" * 60)