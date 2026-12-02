package sourceapi

import (
	"bytes"
	"strings"
	"testing"
)

func TestNativeDecodingPreservesExactBytesAndPrivacy(test *testing.T) {
	native := []byte(`{ "id":"7", "fields":{"summary":"Issue","status":{"name":"Done"},"security":null,"created":"2026-10-01T00:00:00.000+0000","updated":"2026-10-02T00:00:00.000+0000"}}`)
	page := append(append([]byte(`{"issues":[`), native...), []byte(`]}`)...)
	records, err := DecodePage("jira", "issue", "91", page, 100, false)
	if err != nil || len(records) != 1 || !bytes.Equal(records[0].Raw, native) || records[0].Status != "Done" || records[0].Private {
		test.Fatal("native values or bytes changed", records, err)
	}
	private := bytes.Replace(page, []byte(`"security":null`), []byte(`"security":{"id":"restricted"}`), 1)
	records, err = DecodePage("jira", "issue", "91", private, 100, false)
	if err != nil || !records[0].Private {
		test.Fatal("private issue not classified", err)
	}
	for _, invalid := range [][]byte{
		bytes.Replace(page, []byte(`"security":null,`), nil, 1),
		bytes.Replace(page, []byte(`"id":"7"`), []byte(`"id":"007"`), 1),
		bytes.Replace(page, []byte(`"created":"2026-10-01T00:00:00.000+0000"`), []byte(`"created":null`), 1),
		append(page, []byte(`{}`)...),
	} {
		if _, err := DecodePage("jira", "issue", "91", invalid, 100, false); err == nil {
			test.Fatal("ambiguous source accepted", string(invalid))
		}
	}
}

func TestNativeDecoderRejectsDuplicateAndWrongScope(test *testing.T) {
	row := `{"id":7,"title":"Issue","state":"open","created_at":"2026-10-01T00:00:00Z","updated_at":"2026-10-02T00:00:00Z"}`
	for _, payload := range []string{"[" + row + "," + row + "]", "null", "[" + strings.Replace(row, `"id":7`, `"id":-1`, 1) + "]"} {
		if _, err := DecodePage("github", "issue", "42", []byte(payload), 100, false); err == nil {
			test.Fatal("invalid page accepted")
		}
	}
	if _, err := DecodePage("jira", "board", "91", []byte(`{"id":92,"name":"wrong board"}`), 100, false); err == nil {
		test.Fatal("foreign scope accepted")
	}
	if records, err := DecodePage("github", "issue", "42", []byte("["+row+"]"), 100, true); err != nil || !records[0].Private {
		test.Fatal("private repository classification lost")
	}
}

func TestSelectedSharedBoardScopePreservesNativeIdentity(test *testing.T) {
	if SelectedBoardID("100:91") != "91" {
		test.Fatal("selected Product board did not map to its provider board")
	}
	board := []byte(`{"id":91,"name":"Selected board"}`)
	records, err := DecodePage("jira", "board", "100:91", board, 100, false)
	if err != nil || len(records) != 1 || records[0].ID != "91" || !bytes.Equal(records[0].Raw, board) {
		test.Fatal("the selected board must retain its native payload", err)
	}
	for _, scope := range []string{"", "100:92", "200:091", "0:91", "100:0", "0100:91", "100:91:1", "100:+91", "99999999999999999999:91"} {
		if _, err := DecodePage("jira", "board", scope, board, 100, false); err == nil {
			test.Fatalf("foreign or invalid board admitted: %s", scope)
		}
	}
	for _, scope := range []string{"", "100", "200:091", "0:91", "100:0", "0100:91", "100:91:1", "100:+91", "99999999999999999999:91"} {
		if SelectedBoardID(scope) != "" {
			test.Fatalf("invalid selection admitted: %s", scope)
		}
	}
}

func TestSelectedJiraIssueScopePreservesSourceDatesAndRejectsForeignProjects(test *testing.T) {
	issue := []byte(`{"id":"7","self":"https://jira.example.test/rest/api/3/issue/7","fields":{"project":{"id":"100"},"summary":"Issue","status":{"name":"Done"},"security":null,"created":"2026-10-01T00:00:00.000+0000","updated":"2026-10-02T00:00:00.000+0000"}}`)
	page := append(append([]byte(`{"issues":[`), issue...), []byte(`]}`)...)
	records, err := DecodePage("jira", "issue", "100:91", page, 100, false)
	if err != nil || len(records) != 1 || records[0].ID != "7" || records[0].Status != "Done" ||
		records[0].Created.Format("2006-01-02") != "2026-10-01" || records[0].Revision != "2026-10-02T00:00:00Z" ||
		!bytes.Equal(records[0].Raw, issue) {
		test.Fatalf("selected issue lost its source fields: %+v, %v", records, err)
	}
	for _, scope := range []string{"101:91", "100:92:1", "0100:91"} {
		if _, err := DecodePage("jira", "issue", scope, page, 100, false); err == nil {
			test.Fatalf("foreign project accepted: %s", scope)
		}
	}
	withoutProject := bytes.Replace(issue, []byte(`"project":{"id":"100"},`), nil, 1)
	if _, err := DecodePage("jira", "issue", "100:91", append(append([]byte(`{"issues":[`), withoutProject...), []byte(`]}`)...), 100, false); err == nil {
		test.Fatal("unqualified issue accepted")
	}
}
