"""Independently scheduled, fail-closed execution deadline fence."""

from tools_facade.executions import ExecutionStore


def main():
    ExecutionStore().fence_due()


if __name__ == "__main__":
    main()
