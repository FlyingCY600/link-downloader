package baidu

import (
	"context"
	"errors"
	"io"
	"net/http"
	"strings"
	"testing"

	"pandl/internal/account"
)

type quotaReply string

func (q quotaReply) RoundTrip(req *http.Request) (*http.Response, error) {
	return &http.Response{StatusCode: 200, Header: make(http.Header), Request: req, Body: io.NopCloser(strings.NewReader(string(q)))}, nil
}

func TestQuotaLoginCode(t *testing.T) {
	for _, tc := range []struct {
		reply   quotaReply
		expired bool
		free    int64
	}{
		{`{"errno":-6}`, true, -1},
		{`{"errno":-9}`, false, -1},
		{`{"errno":0}`, false, -1},
		{`{"errno":0,"total":100,"used":20}`, false, 80},
	} {
		v := &visit{r: &Resolver{}, c: &http.Client{Transport: tc.reply}}
		free, _, err := v.quota(context.Background())
		if errors.Is(err, account.ErrExpired) != tc.expired || free != tc.free || (err != nil) != (tc.free < 0) {
			t.Errorf("容量：%v，错误：%v", free, err)
		}
	}
}

type loginStatusReply struct {
	status int
	body   quotaReply
}

func (r loginStatusReply) RoundTrip(req *http.Request) (*http.Response, error) {
	resp, err := r.body.RoundTrip(req)
	resp.StatusCode = r.status
	return resp, err
}

func TestLoginStatusNeedsEvidence(t *testing.T) {
	const good = `{"errno":0,"login_info":{"uk":113,"username":"one"}}`
	saved := account.Account{Provider: "baidu", UID: "113", Nickname: "one"}
	for _, tc := range []struct {
		status int
		body   quotaReply
	}{
		{502, `{}`},
		{503, `{"errno":-6}`},
		{429, good},
		{200, `{}`},
		{200, `{"message":"busy"}`},
		{200, `{"login_info":{"uk":113}}`},
		{200, `{"errno":0}`},
		{200, `{"errno":0,"login_info":{"uk":0}}`},
		{200, `{"errno":-6}`},
		{200, good},
	} {
		login := NewLoginer(&http.Client{Transport: loginStatusReply{tc.status, tc.body}})
		got, err := login.Check(context.Background(), saved)
		expired := tc.status == 200 && tc.body == `{"errno":-6}`
		valid := tc.status == 200 && tc.body == good
		if (err == nil) != valid || errors.Is(err, account.ErrExpired) != expired || got.UID != saved.UID || got.Nickname != saved.Nickname {
			t.Errorf("状态 %d，回信 %s，验证结果 %v", tc.status, tc.body, err)
		}
	}
}
