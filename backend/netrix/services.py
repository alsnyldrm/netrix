import ipaddress
import json
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import BigInteger, String, cast, delete, func, inspect, or_, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import defer, selectinload

from . import models as m
from . import schemas as s
from .configuration.validation import BackupError, require_ssh_backup
from .core import now, read_only_transaction, redis_client
from .discovery.neighbor_labels import neighbor_label
from .identity.permissions import SUPER_ADMIN_EMAIL, is_admin, is_super_admin
from .identity.security import audit, encrypt
from .ipam.schemas import DNSInput

RESOURCES = {
    "institutions": (m.Institution, s.InstitutionInput),
    "cabinets": (m.Cabinet, s.CabinetInput),
    "operating-systems": (m.OperatingSystem, s.OperatingSystemInput),
    "dns-servers": (m.DNSServer, DNSInput),
    "integrations": (m.Integration, None),
    "backup-groups": (m.BackupGroup, s.BackupGroupInput),
    "sites": (m.Site, s.SiteInput),
    "device-types": (m.DeviceType, s.DeviceTypeInput),
    "vrfs": (m.VRF, s.VRFInput),
    "vlans": (m.VLAN, s.VLANInput),
    "devices": (m.Device, s.DeviceInput),
    "addresses": (m.IPAddress, s.IPInput),
    "scopes": (m.Scope, s.ScopeInput),
    "credentials": (m.Credential, s.CredentialInput),
    "rules": (m.AlertRule, s.RuleInput),
    "interfaces": (m.Interface, None),
    "jobs": (m.Job, None),
    "observations": (m.Observation, None),
    "links": (m.Link, None),
    "snapshots": (m.Snapshot, None),
    "alerts": (m.Alert, None),
    "events": (m.Event, None),
    "audit": (m.Audit, None),
    "users": (m.User, s.UserInput),
}
HIDDEN = {"password_hash", "encrypted_secret", "encrypted_content", "active_key", "approved_config_hash"}
SNMP_PROTOCOLS = ("snmpv3", "snmpv2c")
CONNECTION_TESTS = {"test_snmp": "snmpv3", "test_snmpv2c": "snmpv2c", "test_ssh": "ssh", "test_api": "rest"}
IDENTITY_CONNECTION_FIELDS = (
    "management_ip",
    "vrf_id",
    "adapter",
    "snmp_credential_id",
    "config_credential_id",
    "snmp_port",
    "config_port",
    "ssh_trust_host_key",
    "identity_path",
)


def serialize(obj):
    result = {}
    for col in inspect(obj).mapper.column_attrs:
        if (
            col.key in HIDDEN
            or col.key.startswith(("encrypted_mfa_", "mfa_"))
            or (isinstance(obj, m.Integration) and col.key == "evidence")
        ):
            continue
        value = getattr(obj, col.key)
        if isinstance(obj, m.Link) and col.key in ("remote_name", "remote_port", "interface_name"):
            value = neighbor_label(value)
        if isinstance(obj, m.Job) and obj.kind == "compare" and col.key == "result":
            value = {k: v for k, v in value.items() if k != "diff"}
        if isinstance(value, datetime):
            value = value.isoformat()
        if isinstance(value, Decimal):
            value = int(value)
        result[col.key] = value
    if isinstance(obj, m.User):
        result["mfa_enabled"] = bool(obj.encrypted_mfa_secret)
    if isinstance(obj, m.IPObservation):
        result["data"] = obj.data
    if isinstance(obj, m.Observation):
        result["evidence"] = obj.evidence
    if isinstance(obj, m.IPAMResult):
        result.update(values=obj.values, address_scope=obj.address_scope, issues=obj.issues, steps=obj.steps)
    if isinstance(obj, m.Link):
        result.update(interface_name=obj.interface_name, evidence=obj.evidence)
        from .discovery.link_edits import confidence, name_label, peer_id, port_label
        from .discovery.neighbor_detail import remote_port

        result["observed_remote_name"] = neighbor_label(obj.remote_name)
        result["observed_remote_port"] = remote_port(obj.evidence or {}, obj.remote_port)
        result["remote_name"] = name_label(obj)
        result["remote_port"] = port_label(obj)
        result["remote_device_id"] = peer_id(obj)
        result["confidence"] = confidence(obj)
        result["has_manual_changes"] = (
            obj.manual_remote_name is not None or obj.manual_remote_port is not None
        )
        result["local_aggregate"] = (obj.evidence or {}).get("local_aggregate")
    if isinstance(obj, m.Device):
        result["kind_name"] = obj.device_type.name if obj.device_type else obj.kind
    if isinstance(obj, m.Scope):
        result["credential_ids"] = obj.credential_ids
        result["device_model_profiles"] = obj.device_model_profiles
    return result


def get(db, model, id):
    row = db.get(model, id)
    if not row:
        raise HTTPException(404, "Kayıt bulunamadı")
    return row


def require_ref(db, model, id):
    return get(db, model, id) if id else None


def lock_vrf(db, vrf_id):
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy import text

        db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": "vrf:" + vrf_id})
        row = db.scalar(select(m.VRF).where(m.VRF.id == vrf_id).with_for_update(read=True))
        if not row:
            raise HTTPException(422, "VRF bulunamadı")
        return row
    # Serialize IP writers on a dedicated state row, not their shared FK parent.
    # An exclusive lock on vrfs also blocks unrelated scope/device FK inserts.
    # Upsert both initializes the mutex safely and performs a real version write
    # for Galera certification. Acquire it before establishing a read snapshot.
    if db.get_bind().dialect.name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:
        from sqlalchemy.dialects.mysql import insert

    statement = insert(m.SystemState).values(key="vrf:" + vrf_id, value="1")
    version = cast(cast(m.SystemState.value, BigInteger) + 1, String(100))
    if db.get_bind().dialect.name == "sqlite":
        statement = statement.on_conflict_do_update(index_elements=["key"], set_={"value": version})
    else:
        statement = statement.on_duplicate_key_update(value=version)
    rewind = read_only_transaction(db)
    try:
        db.execute(statement)
    except OperationalError as exc:
        # MariaDB snapshot isolation (1020) rejects the mutex write when another
        # writer bumped it after this transaction's first read, e.g. the
        # authenticated-user lookup. Only reads are lost by dropping that snapshot.
        if not rewind or exc.orig is None or not exc.orig.args or exc.orig.args[0] != 1020:
            raise
        db.rollback()
        db.execute(statement)
    # A current shared read validates the parent without blocking FK checks.
    row = db.scalar(select(m.VRF).where(m.VRF.id == vrf_id).with_for_update(read=True))
    if not row:
        raise HTTPException(422, "VRF bulunamadı")
    return row


def validate_relations(db, name, data, row_id=None, *, lock=True):
    from .ipam.locations import validate_location_relations

    validate_location_relations(db, name, data, row_id)
    if "vrf_id" in data:
        vlan_metadata = False
        if name == "vlans" and row_id:
            current = get(db, m.VLAN, row_id)
            vlan_metadata = current.vrf_id == data["vrf_id"] and current.cidr == data["cidr"]
        if lock and name != "scopes" and not vlan_metadata:
            lock_vrf(db, data["vrf_id"])
        else:
            get(db, m.VRF, data["vrf_id"])
    if data.get("site_id"):
        require_ref(db, m.Site, data["site_id"])
    if name == "sites" and row_id:
        if db.scalar(
            select(m.Scope.id)
            .where(
                m.Scope.site_id == row_id,
                m.Scope.institution_id.is_not(None),
                m.Scope.institution_id != data["institution_id"],
            )
            .limit(1)
        ):
            raise HTTPException(409, "Önce bu lokasyonu kullanan keşif kapsamlarının kurumunu güncelleyin")
    if name == "devices":
        if not db.scalar(select(m.DeviceType.id).where(m.DeviceType.code == data["kind"])):
            raise HTTPException(422, "Cihaz türü bulunamadı; Cihaz Türü menüsündeki kayıtlı bir türü seçin")
        require_ref(db, m.BackupGroup, data.get("backup_group_id"))
        for key, protocols in [
            ("snmp_credential_id", SNMP_PROTOCOLS),
            ("config_credential_id", ["rest"] if data["adapter"] == "rest" else ["ssh"]),
        ]:
            if data.get(key) and get(db, m.Credential, data[key]).protocol not in protocols:
                raise HTTPException(422, "Erişim profilinin protokolü adaptörle uyumlu değil")
        if data["backup_interval"] and not data.get("config_credential_id"):
            raise HTTPException(422, "Yedekleme için erişim profili gerekli")
        if data["backup_interval"] and data["adapter"] == "rest":
            raise HTTPException(422, BackupError.MESSAGES["ssh_required"])
        if row_id:
            device = get(db, m.Device, row_id)
            if data["vrf_id"] != device.vrf_id and db.scalar(
                select(m.Interface.id).where(m.Interface.device_id == row_id).limit(1)
            ):
                raise HTTPException(409, "Arayüzleri bulunan cihazın VRF bilgisi değiştirilemez")
    if name == "vlans":
        require_ref(db, m.DNSServer, data.get("dns_server_id"))
        network = ipaddress.ip_network(data["cidr"])
        for prefix in db.scalars(
            select(m.VLAN).where(
                m.VLAN.vrf_id == data["vrf_id"], m.VLAN.id != (row_id or ""), m.VLAN.cidr.is_not(None)
            )
        ):
            other = ipaddress.ip_network(prefix.cidr)
            if other.version == network.version and other.overlaps(network):
                raise HTTPException(409, "VLAN IP blokları çakışıyor")
        if (
            row_id
            and get(db, m.VLAN, row_id).cidr == data["cidr"]
            and (get(db, m.VLAN, row_id).vrf_id != data["vrf_id"])
        ):
            for address in db.scalars(select(m.IPAddress).where(m.IPAddress.vlan_id == row_id)):
                if data["vrf_id"] != address.vrf_id or ipaddress.ip_address(address.address) not in network:
                    raise HTTPException(409, "Mevcut IP atamaları yeni VLAN bloğuyla uyumsuz")
    if name == "addresses":
        if row_id:
            previous = get(db, m.IPAddress, row_id)
            if previous.address != data["address"] and db.scalar(
                select(m.IPObservation.id).where(m.IPObservation.address_id == row_id).limit(1)
            ):
                raise HTTPException(409, "Kaynaklardan gelen IP adresi değiştirilemez")
        if data.get("device_id"):
            device = get(db, m.Device, data["device_id"])
            if device.archived or device.vrf_id != data["vrf_id"]:
                raise HTTPException(422, "Bağlı cihaz aynı VRF içinde ve aktif envanterde olmalı")
        prefix = get(db, m.VLAN, data["vlan_id"])
        if prefix.network_type == "public" and not row_id:
            data["status"] = "active"
        address, network = ipaddress.ip_address(data["address"]), ipaddress.ip_network(prefix.cidr)
        if prefix.vrf_id != data["vrf_id"] or address not in network:
            raise HTTPException(422, "Adres seçilen VLAN veya VRF içinde değil")
        if (
            network.version == 4
            and network.prefixlen < 31
            and address in (network.network_address, network.broadcast_address)
        ):
            raise HTTPException(422, "Ağ/yayın adresi atanamaz")
        if data.get("interface_id"):
            interface = get(db, m.Interface, data["interface_id"])
            device = get(db, m.Device, interface.device_id)
            if data.get("device_id") and data["device_id"] != device.id:
                raise HTTPException(422, "Arayüz seçilen bağlı cihaza ait değil")
            if interface.is_deleted or device.archived:
                raise HTTPException(422, "Arayüz aktif envanterde değil")
            data["device_id"] = device.id
            if device.vrf_id != data["vrf_id"] or (prefix.site_id and prefix.site_id != device.site_id):
                raise HTTPException(422, "Arayüzün VRF veya lokasyon bilgisi VLAN ile uyumsuz")
    if name == "scopes":
        site = get(db, m.Site, data["site_id"]) if data.get("site_id") else None
        # Legacy clients can omit the institution when the location determines it.
        if not data.get("institution_id") and site:
            data["institution_id"] = site.institution_id
        if data.get("institution_id"):
            institution = db.scalar(
                select(m.Institution).where(m.Institution.id == data["institution_id"]).with_for_update()
            )
            if not institution:
                raise HTTPException(422, "Kurum bulunamadı")
            institution.lock_version += 1
            db.flush()
            if site and site.institution_id != institution.id:
                raise HTTPException(422, "Lokasyon seçilen kuruma ait değil")
        for profile_id in data["credential_ids"]:
            if get(db, m.Credential, profile_id).protocol not in SNMP_PROTOCOLS:
                raise HTTPException(422, "Keşif SNMPv3 veya SNMPv2c profili gerektirir")
    if name == "rules" and row_id and not data["enabled"]:
        for alert in db.scalars(
            select(m.Alert).where(m.Alert.rule_id == row_id, m.Alert.active_key.is_not(None))
        ):
            alert.state, alert.active_key, alert.resolved_at = "resolved", None, now()


def save_resource(db, name, payload, user, row_id=None, *, commit=True, manual_fields=None):
    if name not in RESOURCES or RESOURCES[name][1] is None:
        raise HTTPException(405, "Bu kaynak salt okunur")
    model, schema = RESOURCES[name]
    if name in ("credentials", "users") and not is_admin(user):
        raise HTTPException(403, "Yönetici yetkisi gerekli")
    if name == "users" and row_id:
        raise HTTPException(405, "Kullanıcı parolası için parola değiştirme işlemini kullanın")
    value = schema.model_validate(payload)
    data = value.model_dump()
    if name == "users":
        if not is_super_admin(user) and (
            data["role"] != "viewer" or data["ssh_access"] or data["email"] == SUPER_ADMIN_EMAIL
        ):
            raise HTTPException(403, "Rol ve SSH yetkisini yalnızca süper yönetici atayabilir")
        if data["role"] == "super_admin" and data["email"] != SUPER_ADMIN_EMAIL:
            raise HTTPException(
                422, "Süper yönetici rolünü hesap açıldıktan sonra Ekip & yetkiler ekranından atayın"
            )
        if data["email"] == SUPER_ADMIN_EMAIL and data["role"] != "super_admin":
            raise HTTPException(422, "Tanımlı uygulama sahibi süper yönetici rolünü kullanmalıdır")
    if name in ("sites", "cabinets"):
        from .ipam import patch_links

        patch_links.lock(db)
    if name == "devices" and row_id:
        row = db.scalar(
            select(model)
            .where(model.id == row_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not row:
            raise HTTPException(404, "Kayıt bulunamadı")
    else:
        row = get(db, model, row_id) if row_id else model()
    if name == "devices" and row_id and "is_vip" not in value.model_fields_set:
        data["is_vip"] = row.is_vip
    identify_changed = name == "devices" and (
        not row_id
        or any(
            getattr(row, key) != data[key]
            for key in (*IDENTITY_CONNECTION_FIELDS, "vendor", "model", "kind", "lifecycle_status")
        )
    )
    if name == "vlans" and row_id:
        for key in ("ping_enabled", "ping_interval"):
            if key not in value.model_fields_set:
                data[key] = getattr(row, key)
    if name == "addresses" and row_id:
        if "description" not in value.model_fields_set:
            data["description"] = row.description
        if "mac_address" not in value.model_fields_set:
            data["mac_address"] = row.mac_address
        hierarchy = {"institution_id", "site_id", "sub_site_id"}
        if not hierarchy.intersection(value.model_fields_set) and data["location"] == row.location:
            # Older clients may update another field without knowing the hierarchy.
            data.update({key: getattr(row, key) for key in hierarchy})
    model_profiles = None
    if name == "scopes":
        model_profiles = data.pop("device_model_profiles")
        if model_profiles is None:
            model_profiles = {
                model: profile
                for model, profile in (row.device_model_profiles if row_id else {}).items()
                if profile in data["credential_ids"]
            }
        normalized = {}
        for model, profile in model_profiles.items():
            key = model.strip().casefold()
            if not key or len(key) > 190 or key in normalized:
                raise HTTPException(422, "Cihaz modeli boş, çok uzun veya birden fazla profile atanmış")
            normalized[key] = profile
        model_profiles = normalized
        if set(model_profiles.values()) - set(data["credential_ids"]):
            raise HTTPException(422, "Cihaz modeli için kapsamda seçili bir SNMP profili kullanın")
    # Serialize prefix resets with collectors before inspecting their current scope.
    prefix_reset = name == "vlans" and row_id and row.cidr != data["cidr"]
    if prefix_reset:
        for vrf in sorted({row.vrf_id, data["vrf_id"]}):
            lock_vrf(db, vrf)
        db.refresh(row, with_for_update=True)
    validate_relations(db, name, data, row_id, lock=not prefix_reset)
    if name == "vlans" and row_id and row.cidr != data["cidr"]:
        from .ipam.vlan_deletion import clear_addresses

        address_ids = list(db.scalars(select(m.IPAddress.id).where(m.IPAddress.vlan_id == row_id)))
        clear_addresses(db, [row_id], address_ids)
        audit(
            db,
            user,
            "update",
            "vlans",
            row_id,
            f"CIDR {row.cidr} → {data['cidr']}; {len(address_ids)} IP kaydı temizlendi",
        )
        row.last_ping_at = None
        row.last_discovery_at = None
    if name == "devices" and (
        not row_id or row.management_ip != data["management_ip"] or row.vrf_id != data["vrf_id"]
    ):
        scope = inventory_scope(db, data["vrf_id"], data["management_ip"])
        row.discovery_scope_id = scope.id
    if name == "device-types":
        if db.scalar(
            select(m.DeviceType.id).where(
                func.lower(m.DeviceType.name) == data["name"].lower(), m.DeviceType.id != (row_id or "")
            )
        ):
            raise HTTPException(409, "Bu cihaz türü adı zaten var")
        if not row_id:
            data["code"] = uuid4().hex[:20]
    if name == "credentials":
        if row_id and row.protocol != data["protocol"]:
            raise HTTPException(409, "Profil protokolü değiştirilemez; yeni bir erişim profili oluşturun")
        data["encrypted_secret"] = encrypt(json.dumps(data.pop("secret")))
    if name == "users":
        from .identity.security import hasher

        data["password_hash"] = hasher.hash(data.pop("password"))
    if name == "addresses" and row_id:
        changes = {
            key: {"previous": getattr(row, key), "current": data[key]}
            for key in ("address", "hostname", "mac_address", "status", "interface_id")
            if getattr(row, key) != data[key]
        }
        if changes:
            db.add(
                m.Event(
                    kind="ip_assignment_change",
                    message="IP ataması güncellendi",
                    details={"address_id": row.id, "changes": changes},
                )
            )
    if name == "devices" and row_id and row.management_ip != data["management_ip"]:
        db.add(
            m.Event(
                device_id=row.id,
                kind="management_ip_change",
                message=f"{row.name}: yönetim adresi değişti",
                details={"previous": row.management_ip, "current": data["management_ip"]},
            )
        )
    if name == "devices" and row_id:
        # Full edit forms include unchanged observations: protect actual edits only.
        # Bulk operations explicitly select fields, including a value already in use.
        changed = {
            key
            for key in ("vendor", "model", "kind")
            if getattr(row, key) != data[key] or key in (manual_fields or ())
        }
        row.manual_identity_fields = sorted(set(row.manual_identity_fields or []) | changed)
    scope_profiles = data.pop("credential_ids") if name == "scopes" else None
    for key, val in data.items():
        setattr(row, key, val)
    db.add(row)
    db.flush()
    if name in ("sites", "cabinets"):
        patch_links.reconcile(db)
    if scope_profiles is not None:
        db.execute(delete(m.ScopeCredential).where(m.ScopeCredential.scope_id == row.id))
        db.add_all(
            m.ScopeCredential(scope_id=row.id, credential_id=id, position=position)
            for position, id in enumerate(scope_profiles)
        )
        db.flush()
        db.expire(row, ["profiles"])
        db.execute(delete(m.ScopeModelProfile).where(m.ScopeModelProfile.scope_id == row.id))
        db.add_all(
            m.ScopeModelProfile(scope_id=row.id, device_model=model, credential_id=profile)
            for model, profile in model_profiles.items()
        )
        db.flush()
        db.expire(row, ["model_profiles"])
    if name == "devices":
        db.expire(row, ["device_type"])
    from .identity.audit_read import RESOURCE_LABELS

    target_label = next(
        (str(getattr(row, key)) for key in ("name", "address", "display_name") if getattr(row, key, None)),
        row.id,
    )
    audit(
        db,
        user,
        "update" if row_id else "create",
        name,
        row.id,
        f"{RESOURCE_LABELS.get(name, 'Kayıt')} “{target_label}” "
        + ("güncellendi" if row_id else "oluşturuldu"),
    )
    identification = None
    if identify_changed:
        try:
            job = enqueue(db, "identify", row.id, user, commit=False)
            identification = {
                "status": "queued",
                "job_id": job.id,
                "message": "Cihaz bilgileri arka planda sorgulanıyor. Görev merkezinden takip edebilirsiniz.",
            }
        except HTTPException as exc:
            if exc.status_code != 422:
                raise
            identification = {"status": "skipped", "message": str(exc.detail) + ". Manuel bilgiler korundu."}
    initial_backup = None
    if name == "devices" and not row_id:
        # The inventory creation is the trigger, including CSV/XLSX imports.
        # Keep the durable job in the same transaction; no network in the API.
        try:
            job = enqueue(db, "backup", row.id, user, commit=False)
            initial_backup = {"status": "queued", "job_id": job.id}
        except HTTPException as exc:
            if exc.status_code != 422:
                raise
            initial_backup = {"status": "skipped", "message": str(exc.detail)}
    if commit:
        db.commit()
        publish()
    result = serialize(row)
    if identification:
        result["identification"] = identification
    if initial_backup:
        result["backup"] = initial_backup
    return result


def list_resource(db, name, limit=100, offset=0, q="", device_id=None):
    if name == "audit":
        from .identity.audit_read import list_entries

        return list_entries(db, limit, offset, q)
    if name not in RESOURCES:
        raise HTTPException(404, "Kaynak bulunamadı")
    model = RESOURCES[name][0]
    stmt = select(model)
    # These fields are never serialized in list responses. Avoid transferring
    # encrypted configs and full source snapshots just to discard them in Python.
    hidden = HIDDEN | ({"evidence"} if model is m.Integration else set())
    options = [defer(getattr(model, key)) for key in hidden if hasattr(model, key)]
    if model is m.Scope:
        options.extend((selectinload(m.Scope.profiles), selectinload(m.Scope.model_profiles)))
    if name == "devices":
        stmt = stmt.where(m.Device.discovery_scope_id.is_not(None))
    if name == "users":
        stmt = stmt.where(m.User.deleted_at.is_(None))
    if name == "jobs":
        # ICMP checks keep their worker state but never enter the task center.
        stmt = stmt.where(m.Job.kind != "ipam_ping", m.Job.archived_at.is_(None))
    if name == "observations":
        # The inventory's last discovery/identity view must not be replaced by
        # independent IPAM bridge/gateway reads stored in the shared journal.
        stmt = stmt.where(m.Observation.source != "ipam_network")
    if name == "links":
        from .discovery.visibility import inventory_links

        stmt = stmt.where(m.Link.is_current.is_(True), m.Link.auto_add_excluded.is_(False), inventory_links())
    if name == "devices":
        stmt = stmt.where(m.Device.archived.is_(False))
    if name == "interfaces":
        stmt = stmt.join(m.Device, m.Interface.device_id == m.Device.id).where(
            m.Interface.is_managed.is_(True), m.Interface.is_deleted.is_(False), m.Device.archived.is_(False)
        )
    if q:
        fields = [
            getattr(model, key)
            for key in (
                "name",
                "management_ip",
                "cidr",
                "address",
                "email",
                "message",
                "kind",
                "status",
                "summary",
            )
            if hasattr(model, key)
        ]
        if fields:
            stmt = stmt.where(
                or_(*[field.ilike("%" + q.replace("%", r"\%").replace("_", r"\_") + "%") for field in fields])
            )
    if device_id and hasattr(model, "device_id"):
        stmt = stmt.where(model.device_id == device_id)
    # Count primary keys only: a derived table of full rows copies every JSON column.
    total = db.scalar(select(func.count()).select_from(stmt.with_only_columns(model.id).subquery()))
    if name == "vlans":
        stmt = stmt.order_by(m.VLAN.vid, m.VLAN.domain, m.VLAN.id)
    else:
        stmt = stmt.order_by(model.created_at.desc(), model.id)
    rows = db.scalars(stmt.options(*options).offset(offset).limit(limit)).all()
    items = [serialize(row) for row in rows]
    if name == "jobs":
        from .job_details import summaries

        items = [dict(item, **summary) for item, summary in zip(items, summaries(db, rows))]
    if name == "device-types" and rows:
        counts = dict(
            db.execute(
                select(m.Device.kind, func.count())
                .where(
                    m.Device.kind.in_([row.code for row in rows]),
                    m.Device.archived.is_(False),
                    m.Device.discovery_scope_id.is_not(None),
                )
                .group_by(m.Device.kind)
            ).all()
        )
        for item in items:
            item["device_count"] = counts.get(item["code"], 0)
    if name == "vlans":
        from .ipam.service import vlan_summaries

        items = vlan_summaries(db, rows)
    if name == "addresses":
        from .ipam.service import enrich

        items = enrich(db, rows)
    if name == "snapshots":
        bases = dict(
            db.execute(
                select(m.Device.id, m.Device.base_snapshot_id).where(
                    m.Device.id.in_({r.device_id for r in rows})
                )
            ).all()
        )
        items = [dict(item, is_base=bases.get(item["device_id"]) == item["id"]) for item in items]
    return {"items": items, "total": total, "limit": limit, "offset": offset}


def delete_resource(db, name, id, user):
    if name == "links":
        if not is_admin(user):
            raise HTTPException(403, "Silme için yönetici yetkisi gerekli")
        from .discovery.link_deletions import delete_link

        return delete_link(db, id, user)
    if name not in RESOURCES or RESOURCES[name][1] is None:
        raise HTTPException(405, "Bu kaynak salt okunur")
    if not is_admin(user):
        raise HTTPException(403, "Silme için yönetici yetkisi gerekli")
    if name == "users":
        from .identity.roles import remove

        remove(db, user.id, [id])
        publish()
        return
    model = RESOURCES[name][0]
    row = get(db, model, id)
    if name == "vrfs":
        raise HTTPException(409, "VRF kayıtları geçmişi korumak için silinemez")
    if name == "vlans":
        from .ipam.vlan_deletion import remove

        return remove(db, [id], user)
    if name == "device-types":
        if row.code == "other":
            raise HTTPException(409, "Varsayılan cihaz türü silinemez; adını düzenleyebilirsiniz")
        if db.scalar(select(m.Device.id).where(m.Device.kind == row.code).limit(1)):
            raise HTTPException(
                409, "Bu türü kullanan cihazlar var (arşiv dahil). Önce cihazlara başka bir tür atayın"
            )
    if name == "devices":
        row.archived = True
        row.lifecycle_status = "retired"
        row.backup_interval = 0
    else:
        db.delete(row)
    from .identity.audit_read import RESOURCE_LABELS

    target_label = next(
        (str(getattr(row, key)) for key in ("name", "address", "display_name") if getattr(row, key, None)), id
    )
    audit(
        db,
        user,
        "archive" if name == "devices" else "delete",
        name,
        id,
        f"{RESOURCE_LABELS.get(name, 'Kayıt')} “{target_label}” "
        + ("arşivlendi" if name == "devices" else "silindi"),
    )
    db.commit()
    publish()


def in_scope(address, scope):
    ip = ipaddress.ip_address(address)
    network = ipaddress.ip_network(scope.cidr)
    return (
        scope.enabled
        and ip in network
        and not any(ip in ipaddress.ip_network(cidr) for cidr in scope.exclusions)
    )


def authorized_device(db, device):
    if device.archived:
        raise ValueError("Cihaz arşivlenmiş; bağlantı testi ve cihaz sorguları çalıştırılamaz.")
    if device.lifecycle_status in ("retired", "planned", "maintenance"):
        raise ValueError("Cihaz aktif durumda değil. Cihaz ayarlarında yaşam döngüsünü Aktif yapıp kaydedin.")


def connection_profile(db, device, protocol):
    profile_id = device.snmp_credential_id if protocol in SNMP_PROTOCOLS else device.config_credential_id
    profile = db.get(m.Credential, profile_id) if profile_id else None
    if not profile or profile.protocol != protocol:
        return None
    if protocol == "rest" and device.adapter != "rest":
        return None
    if protocol == "ssh" and device.adapter == "rest":
        return None
    return profile


def connection_test_options(db, device):
    options = []
    for protocol, label in (("snmpv3", "SNMPv3"), ("snmpv2c", "SNMPv2c"), ("ssh", "SSH"), ("rest", "API")):
        profile = connection_profile(db, device, protocol)
        options.append(
            {
                "protocol": protocol,
                "label": label,
                "enabled": profile is not None,
                "profile_name": profile.name if profile else None,
                "port": device.snmp_port if protocol in SNMP_PROTOCOLS else device.config_port,
                "path": device.identity_path if protocol == "rest" else None,
            }
        )
    reason = ""
    try:
        authorized_device(db, device)
    except ValueError as exc:
        reason = str(exc)
    return {
        "device_id": device.id,
        "target": device.management_ip,
        "protocols": options,
        "can_test": not reason and any(option["enabled"] for option in options),
        "reason": reason
        or ("" if any(option["enabled"] for option in options) else "Önce cihaza bir erişim profili atayın."),
    }


def backup_profile(db, device):
    profile = db.get(m.Credential, device.config_credential_id) if device.config_credential_id else None
    return require_ssh_backup(device, profile)


def enqueue(db, kind, target_id, user=None, *, commit=True, ipam_origin=None):
    from .ipam.jobs import KINDS, validate_target
    from .ipam.triggers import allowed_origin

    if kind not in (*KINDS, "discovery", "backup", "compare", "identify", *CONNECTION_TESTS):
        raise HTTPException(422, "Geçersiz görev türü")
    if kind in KINDS:
        if not allowed_origin(kind, ipam_origin, user.id if user else None):
            raise HTTPException(409, "IPAM işi yetkili kullanıcı eylemi veya tanımlı zamanlama gerektirir")
        target = validate_target(db, kind, target_id)
    elif kind == "discovery":
        target = get(db, m.Scope, target_id)
        if not target.enabled:
            raise HTTPException(422, "Keşif kapsamı devre dışı")
    else:
        target = get(db, m.Device, target_id)
        try:
            authorized_device(db, target)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if kind in CONNECTION_TESTS:
            if not connection_profile(db, target, CONNECTION_TESTS[kind]):
                raise HTTPException(422, "Seçilen protokol için cihaza uyumlu bir erişim profili atanmamış")
        elif kind in ("backup", "compare"):
            try:
                backup_profile(db, target)
            except BackupError as exc:
                raise HTTPException(422, str(exc)) from None
        else:
            credential_id = (
                (target.snmp_credential_id or target.config_credential_id)
                if kind == "identify"
                else target.snmp_credential_id
            )
            if not credential_id:
                raise HTTPException(422, "Görev için erişim profili atanmalı")
    if kind != "discovery" and db.scalar(
        select(m.FirmwareTarget.id)
        .where(m.FirmwareTarget.active_device == target_id, m.FirmwareTarget.status == "running")
        .limit(1)
    ):
        raise HTTPException(409, "Cihazda firmware işlemi sürüyor; tamamlanmasını bekleyin")
    key = f"{kind}:{target_id}"
    # Serialize submitters on the target, including scheduled and API requests.
    current = db.scalar(
        select(type(target))
        .where(type(target).id == target_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if current is None:
        raise HTTPException(404, "Görev hedefi artık yok")
    if kind in KINDS:
        validate_target(db, kind, target_id)
    existing = db.scalar(select(m.Job).where(m.Job.active_key == key))
    if existing:
        if kind == "ipam_address_scan" and existing.result.get("address_scope") != [
            target.address,
            target.vrf_id,
            target.vlan_id,
        ]:
            raise HTTPException(409, "IP adresi değişti; önce mevcut taramanın durmasını bekleyin")
        return existing
    job = m.Job(kind=kind, target_id=target_id, active_key=key, requested_by=user.id if user else None)
    if kind in KINDS:
        job.result = {"ipam_origin": ipam_origin}
        if kind == "ipam_address_scan":
            job.total = 1
            job.result = {**job.result, "address_scope": [target.address, target.vrf_id, target.vlan_id]}
    db.add(job)
    db.flush()
    from .identity.audit import record
    from .job_details import DESCRIPTIONS, target_label

    entry = record(
        db,
        user,
        "enqueue",
        "jobs",
        job.id,
        DESCRIPTIONS.get(kind, ("Uygulama görevi", ""))[0] + " kuyruğa alındı",
    )
    entry.details = {**entry.details, "target": target_label(target)}
    if commit:
        db.commit()
        publish(ping_vlan=target_id) if kind == "ipam_ping" else publish()
    return job


def publish(*, ping_vlan=None, ipam_vlan=None):
    # DB is the durable outbox/queue; Redis is a wake-up hint, never the source of truth.
    try:
        client = redis_client()
        client.publish(
            "netrix:events",
            json.dumps({"type": "ipam_ping", "vlan_id": ping_vlan})
            if ping_vlan
            else json.dumps({"type": "ipam_update", "vlan_id": ipam_vlan})
            if ipam_vlan
            else "refresh",
        )
    except Exception:
        pass


def inventory_scope(db, vrf_id, address):
    scope = next(
        (
            scope
            for scope in db.scalars(
                select(m.Scope).where(m.Scope.vrf_id == vrf_id, m.Scope.enabled.is_(True))
            )
            if in_scope(address, scope)
        ),
        None,
    )
    if not scope:
        raise HTTPException(
            422, "Cihaz adresi Envanter > Ağ keşfi bölümünde tanımlanan bir VLAN içinde olmalı"
        )
    return scope
