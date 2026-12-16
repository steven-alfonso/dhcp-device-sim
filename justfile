# Regular deterministic tests: no root, network, containers, or third-party packages.
test:
    python3 -m unittest discover -s tests -v

# Full fake-network lab in a fresh rootless Podman container.
# Requires podman and network access for apt inside the container; slower than `just test`.
test-e2e:
    bash tests/e2e/run-e2e.sh

default: test
