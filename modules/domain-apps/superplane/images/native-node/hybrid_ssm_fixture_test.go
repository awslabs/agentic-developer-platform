package ssm

import (
	"context"
	"errors"
	"testing"

	"go.uber.org/zap"

	"github.com/aws/eks-hybrid/internal/daemon"
)

type superplaneManager struct {
	events      []string
	enableError error
}

func (manager *superplaneManager) EnableDaemon(name string) error {
	manager.events = append(manager.events, "enable:"+name)
	return manager.enableError
}

func (manager *superplaneManager) RestartDaemon(_ context.Context, name string, opts ...daemon.OperationOption) error {
	manager.events = append(manager.events, "restart:"+name)
	options := &daemon.OperationOptions{}
	for _, option := range opts {
		option(options)
	}
	go func() { options.Result <- daemon.Done }()
	return nil
}

func (manager *superplaneManager) GetDaemonStatus(name string) (daemon.DaemonStatus, error) {
	manager.events = append(manager.events, "status:"+name)
	return daemon.DaemonStatusRunning, nil
}

func (*superplaneManager) StartDaemon(string) error   { return nil }
func (*superplaneManager) StopDaemon(string) error    { return nil }
func (*superplaneManager) DisableDaemon(string) error { return nil }
func (*superplaneManager) DaemonReload() error        { return nil }
func (*superplaneManager) Close()                     {}

func TestSuperplaneSSMRestart(t *testing.T) {
	name := SsmDaemonName
	manager := &superplaneManager{}
	service := &ssm{daemonManager: manager, logger: zap.NewNop()}
	if err := service.EnsureRunning(context.Background()); err != nil {
		t.Fatal(err)
	}
	want := []string{"enable:" + name, "restart:" + name, "status:" + name}
	if len(manager.events) != len(want) {
		t.Fatalf("unexpected daemon operations: %v", manager.events)
	}
	for index, event := range want {
		if manager.events[index] != event {
			t.Fatalf("unexpected daemon operations: %v", manager.events)
		}
	}

	manager = &superplaneManager{enableError: errors.New("refused")}
	service.daemonManager = manager
	if err := service.EnsureRunning(context.Background()); err == nil || len(manager.events) != 1 {
		t.Fatalf("failed enable must prevent restart: %v, %v", err, manager.events)
	}
}
