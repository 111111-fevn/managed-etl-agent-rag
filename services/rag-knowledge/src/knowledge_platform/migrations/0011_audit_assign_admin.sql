-- Existing bootstrap administrators need the new explicit scope-assignment capability.
-- Upgrade only the exact bootstrap role; other auditors retain read-only capability.
WITH upgraded AS (
    UPDATE roles SET permissions=array_append(permissions, 'audit:assign'), revision=revision+1
    WHERE name='平台管理员' AND NOT ('audit:assign'=ANY(permissions))
    RETURNING id
)
UPDATE users SET authz_revision=authz_revision+1
WHERE id IN (SELECT ur.user_id FROM user_roles ur JOIN upgraded r ON r.id=ur.role_id);
