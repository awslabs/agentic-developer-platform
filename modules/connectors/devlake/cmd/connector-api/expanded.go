package main

import (
	"fmt"
	"net/url"
	"strconv"
	"strings"
	"time"

	"github.com/apache/devlake/adp/providers"
	"github.com/apache/devlake/core/plugin"
)

// expandedProviderPage adapts discovery to the existing connector contract.
// The caller owns connection/delegation checks and the overall deadline. These
// continuation values must stay inside its authorized durable operation.
func expandedProviderPage(client plugin.ApiClient, provider string, installation bool, namespace, cursor string, limit int, observedAt time.Time) (discoveryPage, error) {
	switch provider {
	case "sonarqube", "jenkins", "argocd", "gitlab", "pagerduty", "linear", "slack":
	default:
		return discoveryPage{}, errUnsupportedCapability
	}
	if installation {
		return discoveryPage{}, errUnsupportedCapability
	}
	request := providers.Request{Provider: provider, Namespace: namespace, Page: 1, Limit: limit, ObservedAt: observedAt}
	prefix := fmt.Sprintf("v1:%s:%d:", provider, limit)
	if cursor != "" {
		value, ok := strings.CutPrefix(cursor, prefix)
		parts := strings.SplitN(value, ":", 2)
		if !ok || len(cursor) > 8192 || len(parts) != 2 {
			return discoveryPage{}, errInvalidPage
		}
		page, err := strconv.Atoi(parts[0])
		if err != nil || page < 2 || page > 5 || strconv.Itoa(page) != parts[0] {
			return discoveryPage{}, errInvalidPage
		}
		native, err := url.QueryUnescape(parts[1])
		if err != nil {
			return discoveryPage{}, errInvalidPage
		}
		request.Page, request.Cursor = page, native
	}
	page, err := providers.Discover(client, request)
	if err != nil {
		if err == providers.ErrRequest {
			return discoveryPage{}, errInvalidPage
		}
		return discoveryPage{}, errSourceUnavailable
	}
	result := discoveryPage{ContractVersion: 1, Items: []discoveryItem{}, Coverage: page.Coverage, Reason: page.Reason}
	for _, scope := range page.Items {
		item := observedItem(scope.Kind, scope.Namespace, scope.NativeID, scope.Name, scope.ObservedAt)
		item.FullName = scope.FullName
		// A GitLab path rename is a changed observation even when its display
		// name and stable native ID remain unchanged.
		if scope.FullName != "" {
			item.SourceRevision = observedItem(scope.Kind, scope.Namespace, scope.NativeID, scope.Name+"\x00"+scope.FullName, scope.ObservedAt).SourceRevision
		}
		result.Items = append(result.Items, item)
	}
	if page.NextPage != 0 {
		result.NextCursor = prefix + strconv.Itoa(page.NextPage) + ":" + url.QueryEscape(page.NextCursor)
	}
	return result, nil
}
