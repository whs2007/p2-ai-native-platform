package visitsvc

import (
	"errors"
	"testing"
)

func TestNormalizeStoreCodeTrimsAndUppercases(t *testing.T) {
	got, err := NormalizeStoreCode("  st-001 ")
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if got != "ST-001" {
		t.Fatalf("want ST-001, got %q", got)
	}
}

func TestNormalizeStoreCodeRejectsEmpty(t *testing.T) {
	_, err := NormalizeStoreCode("   ")
	if !errors.Is(err, ErrEmptyStoreCode) {
		t.Fatalf("want ErrEmptyStoreCode, got %v", err)
	}
}

func TestNormalizeStoreCodeRejectsBadFormat(t *testing.T) {
	_, err := NormalizeStoreCode("ST-ABC")
	if !errors.Is(err, ErrBadStoreCode) {
		t.Fatalf("want ErrBadStoreCode, got %v", err)
	}
}
