package main

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestAcquireUpdateLockKeepsStableFileOnRelease(t *testing.T) {
	root := t.TempDir()
	lockPath := filepath.Join(root, ".agent", "updates", "update.lock")
	release, err := acquireUpdateLock(root)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(lockPath); err != nil {
		t.Fatalf("lock not written while held: %v", err)
	}
	if other, err := acquireUpdateLock(root); err == nil {
		other()
		t.Fatal("second acquisition succeeded while the lock was held")
	}
	release()
	first, err := os.Stat(lockPath)
	if err != nil {
		t.Fatalf("stable update.lock missing after release: %v", err)
	}
	again, err := acquireUpdateLock(root)
	if err != nil {
		t.Fatalf("reacquire after release: %v", err)
	}
	again()
	second, err := os.Stat(lockPath)
	if err != nil || !os.SameFile(first, second) {
		t.Fatalf("update.lock inode changed after reacquire: %v", err)
	}
}

func TestUpdateReleasesLockAfterCompletionAndFailure(t *testing.T) {
	root, _, target := initRecoveryUpdateRepo(t)
	lockPath := filepath.Join(root, ".agent", "updates", "update.lock")
	withDockerActionState(t, "ai_engine\n", map[string]bool{})
	normalRun := runDockerCommandForUpdate
	runDockerCommandForUpdate = func(name string, args ...string) (string, error) {
		if strings.Join(args, " ") == "compose build ai_engine" {
			return "", errors.New("synthetic build failure")
		}
		return normalRun(name, args...)
	}
	updateBackupID = "failed-attempt"
	if err := runUpdate(); err == nil || !strings.Contains(err.Error(), "synthetic build failure") {
		t.Fatalf("expected build failure, got %v", err)
	}
	failedLock, err := os.Stat(lockPath)
	if err != nil {
		t.Fatalf("stable update.lock missing after a failed update: %v", err)
	}

	runDockerCommandForUpdate = normalRun
	updateBackupID = "retry"
	if err := runUpdate(); err != nil {
		t.Fatal(err)
	}
	if head, _ := gitRevParse("HEAD"); head != target {
		t.Fatalf("fixture did not advance Git: %s", head)
	}
	completedLock, err := os.Stat(lockPath)
	if err != nil || !os.SameFile(failedLock, completedLock) {
		t.Fatalf("update.lock inode changed across update runs: %v", err)
	}
}
