package main

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"sync"
	"sync/atomic"
)

type instance struct {
	BaseURL        string `json:"base_url"`
	CredentialFile string `json:"credential_file"`
}

type publication struct {
	Alias, ModelID, Provider, Model string
	Revision                        int64
	Created                         int64
}

type access struct {
	Tenant string
	Status string
	Limits tenantLimits
	Models []publication
}

type catalog interface {
	authorize(ctx context.Context, tenantID, alias string) (access, error)
	targets(context.Context, publication) ([]instance, error)
}

type snapshotEntry struct {
	revision  int64
	instances []instance
}

type pgCatalog struct {
	db        *sql.DB
	refreshMu sync.Mutex
	routes    atomic.Pointer[map[string]snapshotEntry]
}

// A single statement sees a consistent Cogent tenant row, status, limits, grant (or admin flag),
// and enabled registry entry.
func (c *pgCatalog) authorize(ctx context.Context, tenantID, alias string) (access, error) {
	rows, err := c.db.QueryContext(ctx, `
		SELECT t.id,
		       t.status,
		       COALESCE(t.rpm_limit, 0),
		       COALESCE(t.tpm_limit, 0),
		       COALESCE(t.concurrency_limit, 0),
		       p.alias, p.model_id, p.provider, p.model, p.revision, p.created
		FROM tenants t
		LEFT JOIN (
			SELECT r.alias, m.id AS model_id, m.provider, m.model, r.revision,
			       floor(extract(epoch FROM m.created_at))::bigint AS created
			FROM maas_publications r
			JOIN registered_models m ON m.id = r.model_id AND m.enabled
			JOIN model_provider_connections pc ON pc.provider = m.provider AND pc.enabled
			WHERE r.alias = $2
			  AND (
				EXISTS (SELECT 1 FROM maas_grants g WHERE g.tenant_id = $1 AND g.alias = r.alias)
				OR EXISTS (SELECT 1 FROM tenants adm WHERE adm.id = $1 AND adm.is_admin)
			  )
		) p ON t.status = 'active'
		WHERE t.id = $1
		ORDER BY p.alias`, tenantID, alias)
	if err != nil {
		return access{}, err
	}
	defer rows.Close()
	var a access
	for rows.Next() {
		var name, modelID, provider, model sql.NullString
		var version, created sql.NullInt64
		if err := rows.Scan(
			&a.Tenant,
			&a.Status,
			&a.Limits.RPM,
			&a.Limits.TPM,
			&a.Limits.Concurrency,
			&name, &modelID, &provider, &model, &version, &created,
		); err != nil {
			return access{}, err
		}
		if name.Valid {
			a.Models = append(a.Models, publication{
				Alias:    name.String,
				ModelID:  modelID.String,
				Provider: provider.String,
				Model:    model.String,
				Revision: version.Int64,
				Created:  created.Int64,
			})
		}
	}
	return a, rows.Err()
}

func (c *pgCatalog) refresh(ctx context.Context) error {
	// Serialize loads so an older snapshot cannot overwrite a newer one.
	c.refreshMu.Lock()
	defer c.refreshMu.Unlock()
	rows, err := c.db.QueryContext(ctx, "SELECT alias, revision, instances FROM maas_publications")
	if err != nil {
		return err
	}
	defer rows.Close()
	next := make(map[string]snapshotEntry)
	for rows.Next() {
		var alias string
		var entry snapshotEntry
		var data []byte
		if err := rows.Scan(&alias, &entry.revision, &data); err != nil {
			return err
		}
		if err := json.Unmarshal(data, &entry.instances); err != nil {
			return err
		}
		if len(entry.instances) == 0 {
			return errors.New("empty instance pool")
		}
		next[alias] = entry
	}
	if err := rows.Err(); err != nil {
		return err
	}
	c.routes.Store(&next)
	return nil
}

func (c *pgCatalog) cached(p publication) ([]instance, bool) {
	routes := c.routes.Load()
	if routes == nil {
		return nil, false
	}
	entry, ok := (*routes)[p.Alias]
	if !ok || entry.revision != p.Revision {
		return nil, false
	}
	return entry.instances, true
}

func (c *pgCatalog) targets(ctx context.Context, p publication) ([]instance, error) {
	if target, ok := c.cached(p); ok {
		return target, nil
	}
	if err := c.refresh(ctx); err != nil {
		return nil, err
	}
	if target, ok := c.cached(p); ok {
		return target, nil
	}
	return nil, errors.New("publication changed during admission")
}
