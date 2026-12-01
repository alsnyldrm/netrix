"""VLAN IPAM policies and DHCP/VMware source observations."""

import ipaddress
import json
import re
from datetime import timedelta
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import cast, select
from sqlalchemy.dialects.postgresql import INET

from .. import models as m
from ..core import now
from ..identity.security import audit, encrypt
from ..services import get, in_scope, lock_vrf, publish, serialize


def normalized_mac(value):
    compact = re.sub(r"[\s:.\-]", "", value or "").lower()
    # DHCP may prefix an Ethernet hardware identifier with 01.
    if len(compact) == 14 and compact.startswith("01"):
        compact = compact[2:]
    if not re.fullmatch("[0-9a-f]{12}", compact) or compact in ("000000000000", "ffffffffffff"):
        return ""
    return ":".join(compact[i : i + 2] for i in range(0, 12, 2))


def save_settings(db, vlan_id, payload, user):
    vlan = get(db, m.VLAN, vlan_id)
    data = payload.model_dump()
    if payload.dns_server_id:
        get(db, m.DNSServer, payload.dns_server_id)
    for key, value in data.items():
        setattr(vlan, key, value)
    audit(db, user, "ipam_settings", "vlans", vlan.id, "VLAN ayarları güncellendi")
    db.commit()
    publish()
    return vlan_summary(db, vlan)


def scan_boundary(db, vlan):
    if not vlan.cidr:
        raise HTTPException(422, "VLAN için IP bloğu tanımlayın")
    return SimpleNamespace(enabled=True, cidr=vlan.cidr, vrf_id=vlan.vrf_id, exclusions=[], seeds=[])


def ping_availability(observations, *, at=None):
    """Only a recent, explicit ICMP response establishes active IP usage."""
    latest = max(
        (o for o in observations if o.source == "icmp"),
        key=lambda o: (o.observed_at, o.id),
        default=None,
    )
    if (
        not latest
        or latest.observed_at < (at or now()) - timedelta(hours=24)
        or not latest.data.get("present", True)
    ):
        return "unknown"
    return {"reachable": "active", "no_reply": "passive"}.get(latest.data.get("reachability"), "unknown")


def address_subnet(db, query, cidr):
    if cidr and db.get_bind().dialect.name == "postgresql":
        return query.where(cast(m.IPAddress.address, INET).bool_op("<<=")(cast(cidr, INET)))
    return query


def active_address_ids(db, vrf_ids, *, address_id=None, cidr=None):
    # Batch lightweight ping facts; do not resolve device topology to count IPs.
    latest = {}
    query = (
        select(m.IPObservation)
        .join(m.IPAddress, m.IPAddress.id == m.IPObservation.address_id)
        .where(
            m.IPAddress.vrf_id.in_(vrf_ids),
            m.IPObservation.source == "icmp",
            m.IPObservation.observed_at >= now() - timedelta(hours=24),
        )
        .order_by(m.IPObservation.observed_at.desc(), m.IPObservation.id.desc())
    )
    query = address_subnet(db, query, cidr)
    if address_id is not None:
        query = query.where(m.IPObservation.address_id == address_id).limit(1)
    for observation in db.scalars(query):
        latest.setdefault(observation.address_id, observation.data)
    public_query = select(m.IPAddress.id).join(m.VLAN, m.VLAN.id == m.IPAddress.vlan_id).where(
        m.VLAN.network_type == "public", m.IPAddress.vrf_id.in_(vrf_ids),
        m.IPAddress.status == "active",
    )
    public_query = address_subnet(db, public_query, cidr)
    if address_id is not None:
        public_query = public_query.where(m.IPAddress.id == address_id)
    return set(db.scalars(public_query)) | {
        id
        for id, data in latest.items()
        if data.get("present", True) and data.get("reachability") == "reachable"
    }


def vlan_summaries(db, prefixes):
    if not prefixes:
        return []
    assignments = {}
    vrf_ids = {p.vrf_id for p in prefixes}
    cidr = prefixes[0].cidr if len(prefixes) == 1 else None
    active = active_address_ids(db, vrf_ids, cidr=cidr)
    query = select(m.IPAddress.id, m.IPAddress.vrf_id, m.IPAddress.address, m.IPAddress.status).where(
        m.IPAddress.vrf_id.in_(vrf_ids)
    )
    for id, vrf_id, address, status in db.execute(address_subnet(db, query, cidr)):
        assignments.setdefault(vrf_id, []).append((id, ipaddress.ip_address(address), status))
    result = []
    for prefix in prefixes:
        if not prefix.cidr:
            item = serialize(prefix)
            item.update(
                capacity="0",
                used=0,
                utilization=0,
                vlan=f"VLAN-{prefix.vid} / {prefix.name}",
                display_name=f"VLAN-{prefix.vid} / {prefix.name}",
            )
            result.append(item)
            continue
        network = ipaddress.ip_network(prefix.cidr)
        capacity = network.num_addresses - (2 if network.version == 4 and network.prefixlen < 31 else 0)
        counts = {"active": 0, "reserved": 0}
        used = 0
        for id, ip, status in assignments.get(prefix.vrf_id, ()):
            if ip in network and not (
                network.version == 4
                and network.prefixlen < 31
                and ip in (network.network_address, network.broadcast_address)
            ):
                if status in counts:
                    counts[status] += 1
                used += int(id in active)
        vlan = prefix
        item = serialize(prefix)
        item.update(
            capacity=str(capacity),
            used=used,
            assigned_active=counts["active"],
            reserved=counts["reserved"],
            utilization=round(used * 100 / capacity, 2),
            threshold_exceeded=used * 100 >= capacity * prefix.warning_threshold,
            vlan=f"VLAN-{vlan.vid} / {vlan.name}" if vlan else "VLAN belirtilmedi",
        )
        item["display_name"] = f"{item['vlan']} | {prefix.cidr}"
        result.append(item)
    return result


def vlan_summary(db, prefix):
    return vlan_summaries(db, [prefix])[0]


def targets(db, prefix, discover=False):
    scope = scan_boundary(db, prefix)
    network = ipaddress.ip_network(prefix.cidr)
    if discover:
        if network.version == 6:
            candidates = db.scalars(select(m.IPAddress.address).where(m.IPAddress.vlan_id == prefix.id)).all()
        else:
            candidates = map(str, network.hosts())
    else:
        candidates = db.scalars(select(m.IPAddress.address).where(m.IPAddress.vlan_id == prefix.id)).all()
    return [
        a
        for a in candidates
        if ipaddress.ip_address(a) in network
        and in_scope(a, scope)
        and not any(
            (
                ipaddress.ip_address(a).is_multicast,
                ipaddress.ip_address(a).is_loopback,
                ipaddress.ip_address(a).is_link_local,
                ipaddress.ip_address(a).is_unspecified,
            )
        )
    ]


def save_integration(db, payload, user, id=None):
    row = get(db, m.Integration, id) if id else m.Integration()
    data = payload.model_dump(exclude={"username", "password"})
    changed_target = id and (row.host != payload.host or row.port != payload.port or row.kind != payload.kind)
    if changed_target:
        row.last_success_at = None
    if not id or changed_target or payload.username or payload.password:
        if not payload.username or not payload.password:
            raise HTTPException(422, "Kullanıcı ve parola birlikte gerekli; sunucu değişiminde yeniden girin")
        row.encrypted_secret = encrypt(
            json.dumps({"username": payload.username, "password": payload.password})
        )
    for key, value in data.items():
        setattr(row, key, value)
    db.add(row)
    db.flush()
    audit(db, user, "integration_save", "integrations", row.id, "Entegrasyon ayarları kaydedildi")
    db.commit()
    publish()
    return serialize(row)


def vlan_for(db, address, prefixes):
    ip = ipaddress.ip_address(address)
    eligible = [p for p in prefixes if p.cidr and ip in ipaddress.ip_network(p.cidr)]
    if len({p.vrf_id for p in eligible}) > 1:
        return None  # A source without VRF evidence cannot disambiguate duplicate IP spaces.
    eligible.sort(key=lambda p: ipaddress.ip_network(p.cidr).prefixlen, reverse=True)
    return eligible[0] if eligible else None


def observe(db, prefix, address, source, source_key, data, *, create=True):
    ip = ipaddress.ip_address(address)
    network = ipaddress.ip_network(prefix.cidr)
    if ip not in network or ip.is_multicast or ip.is_link_local or ip.is_loopback or ip.is_unspecified:
        return None
    if (
        network.version == 4
        and network.prefixlen < 31
        and ip in (network.network_address, network.broadcast_address)
    ):
        return None
    lock_vrf(db, prefix.vrf_id)
    # A collector may have read the prefix before deletion or a CIDR reset.
    # Compare raw columns so an existing ORM snapshot cannot hide the change.
    current = db.execute(
        select(m.VLAN.cidr, m.VLAN.vrf_id).where(m.VLAN.id == prefix.id).with_for_update()
    ).first()
    if current is None or tuple(current) != (prefix.cidr, prefix.vrf_id):
        return None
    row = db.scalar(
        select(m.IPAddress).where(m.IPAddress.vrf_id == prefix.vrf_id, m.IPAddress.address == str(ip))
    )
    if not row and not create:
        return None
    if not row:
        row = m.IPAddress(
            address=str(ip),
            vrf_id=prefix.vrf_id,
            vlan_id=prefix.id,
            status="reserved" if source == "windows_dhcp" and data.get("reserved", True) else "active",
        )
        db.add(row)
        db.flush()
    observed = db.scalar(
        select(m.IPObservation).where(
            m.IPObservation.address_id == row.id,
            m.IPObservation.source == source,
            m.IPObservation.source_key == source_key,
        )
    )
    previous = observed.data if observed else {}

    def same(old, new):
        if isinstance(new, dict) and isinstance(old, dict):
            return all(same(old.get(k), v) for k, v in new.items())
        if isinstance(new, list) and isinstance(old, list):
            return len(old) == len(new) and all(same(a, b) for a, b in zip(old, new))
        return old == new or (old in (None, "") and new in (None, ""))

    changed = [
        k
        for k, v in data.items()
        if k not in {"address_scope", "read_context", "observation_id"}
        and not (k == "reachability" and source != "icmp")
        and not same(previous.get(k, True if k == "present" else None), v)
    ]
    if not observed:
        observed = m.IPObservation(address_id=row.id, source=source, source_key=source_key)
        db.add(observed)
    elif changed:
        db.add(
            m.Event(
                kind="ip_observation_change",
                message=f"{row.address}: {source} bilgisi değişti",
                details={
                    "address_id": row.id,
                    "source": source,
                    "changed_fields": sorted(changed),
                },
            )
        )
    observed.data, observed.observed_at = data, now()
    db.flush()
    return row


def observations(db, rows):
    ids = [r.id for r in rows]
    result = {id: [] for id in ids}
    for obs in db.scalars(select(m.IPObservation).where(m.IPObservation.address_id.in_(ids))):
        result[obs.address_id].append(obs)
    return result


def dns_hostname(obs, vlan):
    return next(
        (
            o.data.get("hostname")
            for o in sorted(obs, key=lambda o: o.observed_at, reverse=True)
            if o.source == "dns"
            and o.source_key == (vlan.dns_server_id or "system")
            and o.observed_at >= now() - timedelta(hours=24)
            and o.data.get("present", True)
            and o.data.get("hostname")
        ),
        "",
    )


def normalized_hostname(value):
    return (value or "").strip().rstrip(".").casefold()


def hostname_vm_records(records, hostname, address, gateway_mac=""):
    """Select one proven VM/NIC, never the first card or a similar short name."""
    name = normalized_hostname(hostname)
    matches = [
        d
        for d in records
        if d.get("record_type") != "host" and name and normalized_hostname(d.get("hostname")) == name
    ]
    owners = {(d.get("integration_id", ""), d.get("vm_id")) for d in matches}
    if len(owners) != 1 or not next(iter(owners))[1]:
        return []
    cards = {}
    for d in matches:
        if not d.get("nic_key") or not normalized_mac(d.get("mac_address")):
            return []
        cards.setdefault(d["nic_key"], []).append(d)
    if any(len({normalized_mac(d["mac_address"]) for d in card}) != 1 for card in cards.values()):
        return []
    own_ip = [card for card in cards.values() if any(d.get("address") == address for d in card)]
    if own_ip:
        return own_ip[0] if len(own_ip) == 1 else []
    if len(cards) == 1:
        return next(iter(cards.values()))
    by_mac = [
        card
        for card in cards.values()
        if gateway_mac and normalized_mac(card[0]["mac_address"]) == gateway_mac
    ]
    return by_mac[0] if len(by_mac) == 1 else []


def guest_ip_vm_records(records, address, gateway_mac=""):
    """A direct guest IP proves one current VM/NIC even when its DNS name differs."""
    matches = [d for d in records if d.get("guest_address") == address and not d.get("matched_by")]
    owners = {(d.get("integration_id", ""), d.get("vm_id"), d.get("nic_key")) for d in matches}
    if len(owners) != 1 or not all(next(iter(owners))[1:]):
        return []
    cards = [d for d in records if (d.get("integration_id", ""), d.get("vm_id"), d.get("nic_key")) in owners]
    macs = {normalized_mac(d.get("mac_address")) for d in cards}
    if len(macs) != 1 or not next(iter(macs)) or (gateway_mac and gateway_mac not in macs):
        return []
    return matches


def vmware_observations(obs, hostname, address, physical):
    recent = [
        o
        for o in obs
        if o.source == "vcenter"
        and o.data.get("record_type") != "host"
        and o.observed_at >= now() - timedelta(hours=24)
        and o.data.get("present", True)
    ]
    records = [
        {
            **o.data,
            "integration_id": o.data.get("integration_id", o.source_key),
            "address": o.data.get("guest_address", "" if o.data.get("matched_by") else address),
            "observation": o,
        }
        for o in recent
    ]
    selected = hostname_vm_records(records, hostname, address, physical["mac_address"])
    if not selected and not physical["mac_conflict"]:
        selected = guest_ip_vm_records(records, address, physical["mac_address"])
    if selected:
        return [d["observation"] for d in selected], normalized_mac(selected[0]["mac_address"])
    # Without either proof, retain the gateway identity boundary for IP reuse safety.
    return [
        o
        for o in recent
        if not physical["mac_address"] or normalized_mac(o.data.get("mac_address")) == physical["mac_address"]
    ], ""


def dhcp_hostname(obs, identity_mac, address=None):
    """Display a current DHCP name only when its client MAC agrees with proven identity."""
    if not identity_mac:
        return ""
    current = [
        o
        for o in obs
        if o.source == "windows_dhcp"
        and o.observed_at >= now() - timedelta(hours=24)
        and o.data.get("present", True)
        and (not address or not o.data.get("address") or o.data["address"] == address)
        and (
            o.data.get("reserved") is True
            or str(o.data.get("lease_state") or "").strip().casefold() in ("active", "activereservation")
        )
    ]
    if {normalized_mac(o.data.get("mac_address")) for o in current} != {identity_mac}:
        return ""
    names = {}
    for observation in sorted(current, key=lambda o: o.observed_at, reverse=True):
        name = (observation.data.get("hostname") or "").strip().rstrip(".")
        if name:
            names.setdefault(normalized_hostname(name), name)
    return next(iter(names.values())) if len(names) == 1 else ""


def enrich(db, rows, *, details=True, include_options=False):
    from .racks import address_locations, manual_location, position_label

    if not rows:
        return []
    prefixes = {p.id: p for p in db.scalars(select(m.VLAN).where(m.VLAN.id.in_({r.vlan_id for r in rows})))}
    local_rows = [r for r in rows if prefixes[r.vlan_id].network_type == "local"]
    grouped = observations(db, local_rows)
    public_vlans = {r.id: r.vlan_id for r in rows if prefixes[r.vlan_id].network_type == "public"}
    public_ids = list(public_vlans)
    grouped.update({id: [] for id in public_ids})
    if public_ids:
        from types import SimpleNamespace
        for ping, observed_at in db.execute(
            select(m.PingState, m.IPObservation.observed_at)
            .join(m.IPObservation, m.IPObservation.ping_id == m.PingState.id)
            .where(m.PingState.address_id.in_(public_ids), m.IPObservation.source == "icmp")
        ):
            grouped[ping.address_id].append(SimpleNamespace(
                id=ping.id, source="icmp", source_key=public_vlans[ping.address_id],
                observed_at=observed_at, data={"reachability": ping.reachability},
            ))
    locations = address_locations(db, rows)
    site_ids = {id for row in rows for id in (row.site_id, row.sub_site_id) if id}
    site_ids.update(p.site_id for p in prefixes.values() if p.site_id)
    sites = {site.id: site for site in db.scalars(select(m.Site).where(m.Site.id.in_(site_ids)))}
    from . import pipeline
    from .connections import Evidence

    stored = {
        r.address_id: r
        for r in db.scalars(select(m.IPAMResult).where(m.IPAMResult.address_id.in_([r.id for r in local_rows])))
    }
    stored = {
        row.id: stored[row.id]
        for row in rows
        if row.id in stored and prefixes[row.vlan_id].network_type == "local"
        and stored[row.id].address_scope == [row.address, row.vrf_id, row.vlan_id]
    }
    from ..sources.resolutions import prepare_read

    prepare_read(db, stored.values(), grouped)
    local_missing = [r for r in rows if r.id not in stored and prefixes[r.vlan_id].network_type == "local"]
    network_evidence = Evidence(db, {r.vrf_id for r in local_missing}) if local_missing else None
    manual_connections = (
        {
            address_id: {"device_name": device_name, "port": port or ""}
            for address_id, device_name, port in db.execute(
                select(m.IPAddress.id, m.Device.name, m.Interface.name)
                .join(m.Device, m.Device.id == m.IPAddress.device_id)
                .outerjoin(
                    m.Interface,
                    (m.Interface.id == m.IPAddress.interface_id)
                    & (m.Interface.device_id == m.Device.id)
                    & m.Interface.is_deleted.is_(False),
                )
                .where(
                    m.IPAddress.id.in_([r.id for r in rows]),
                    m.Device.archived.is_(False),
                    m.Device.vrf_id == m.IPAddress.vrf_id,
                )
            )
        }
        if any(r.device_id for r in rows)
        else {}
    )
    result, scoped_networks = [], {}

    for row in rows:
        item = serialize(row)
        item["managed"] = {
            k: item[k] for k in ("hostname", "mac_address", "operating_system", "location", "cabinet")
        }
        item["manual_location"] = manual_location(row, sites)
        item["manual_connection"] = manual_connections.get(row.id)
        item["rack_location"] = locations.get(row.id)
        item["rack_position"] = position_label(item["rack_location"])
        item["cabinet"] = item["rack_position"] or item["cabinet"]
        obs = sorted(grouped[row.id], key=lambda o: o.observed_at, reverse=True)
        from .address_scan import NETWORK_SOURCE

        if prefixes[row.vlan_id].network_type == "public":
            vlan = prefixes[row.vlan_id]
            item.update(
                network_type="public", sources=["icmp"], scan_status="", scan_result=None,
                availability="active" if row.status == "active" else "passive",
                ping=ping_availability(obs), reachability=next(
                    (o.data.get("reachability") for o in obs if o.source == "icmp"), "unknown"
                ),
                vlan=f"VLAN-{vlan.vid} / {vlan.name}", cidr=vlan.cidr,
                location=getattr(sites.get(row.sub_site_id or row.site_id), "name", "") or row.location
                    or getattr(sites.get(vlan.site_id), "name", ""),
                field_sources={}, connections=[], connection_groups=[],
                address_locked=bool(obs),
            )
            if details:
                item["observations"] = [dict(id=o.id, source="icmp", source_key=o.source_key, observed_at=o.observed_at.isoformat(), data=o.data) for o in obs]
            result.append(item)
            continue

        if row.id in stored:
            obs = [o for o in obs if o.source != NETWORK_SOURCE]
            if details:
                item["observations"] = [serialize(o) for o in obs]
            item["availability"] = ping_availability(obs)
            item["reachability"] = next(
                (o.data.get("reachability") for o in obs if o.source == "icmp"), "unknown"
            )
            item["address_locked"] = bool(obs) or bool(stored[row.id].values)
            item["vlan"] = f"VLAN-{prefixes[row.vlan_id].vid} / {prefixes[row.vlan_id].name}"
            item["cidr"] = prefixes[row.vlan_id].cidr
            item["location"] = (
                getattr(sites.get(row.sub_site_id or row.site_id), "name", "")
                or row.location
                or getattr(sites.get(prefixes[row.vlan_id].site_id), "name", "")
            )
            item["sources"] = sorted({o.source for o in obs})
            pipeline.apply(item, stored[row.id], details=details)
            result.append(item)
            continue

        address_evidence = network_evidence.for_address(db, row, obs)
        if address_evidence is not network_evidence:
            scoped_networks[row.id] = address_evidence
        obs = [o for o in obs if o.source != NETWORK_SOURCE]
        if details:
            item["observations"] = [serialize(o) for o in obs]
        recent = [
            o for o in obs if o.observed_at >= now() - timedelta(hours=24) and o.data.get("present", True)
        ]
        ordered = sorted(recent, key=identity_rank)
        for field in (
            "power_state",
            "reachability",
            "network",
            "vm_host",
            "dvport",
            "dvswitch",
        ):
            if not item.get(field):
                item[field] = next(
                    (
                        o.data[field]
                        for o in (recent if field == "reachability" else ordered)
                        if o.data.get(field)
                    ),
                    "",
                )
        vlan = prefixes[row.vlan_id]
        physical = address_evidence.resolve(row, vlan)
        item["hostname"] = dns_hostname(recent, vlan)
        from .vmware_hosts import select_host

        host = (
            select_host(
                obs,
                row.address,
                physical["mac_address"],
                at=network_evidence.at,
                lifetime=timedelta(seconds=max(300, min(vlan.discovery_interval * 2, 86400))),
            )
            if not physical["mac_conflict"]
            else None
        )
        if host:
            physical = address_evidence.resolve(row, vlan, host=host)
            if details:
                item["host_nics"] = host.get("physical_nics", [])
            item["vmware_host"] = {
                k: host.get(k) for k in ("host_id", "host_uuid", "hostname", "vmkernel_device")
            }
        vm_observations, vm_mac = vmware_observations(obs, item["hostname"], row.address, physical)
        if vm_mac:
            physical = address_evidence.resolve(row, vlan, identity_mac=vm_mac, identity_source="vcenter")
        item.update(physical)
        if details:
            if host:
                item["physical_nics"] = item["host_nics"]
            else:
                nics = {
                    c["mac_address"]: {"device": c["nic"], "mac_address": c["mac_address"], "link_up": True}
                    for c in physical["connections"]
                    if c.get("nic") and c.get("mac_address") and not physical["connection_ambiguous"]
                }
                item["physical_nics"] = list(nics.values())
        vm_owners = {
            (o.data.get("integration_id", o.source_key), o.data.get("vm_id")) for o in vm_observations
        }
        item["operating_system"] = (
            next((o.data["operating_system"] for o in vm_observations if o.data.get("operating_system")), "")
            if len(vm_owners) <= 1 and not item["mac_conflict"]
            else ""
        )
        if host and not vm_observations:
            item["operating_system"] = host.get("operating_system", "")
        hostname_source = "dns" if item["hostname"] else ""
        if not item["hostname"] and vm_mac and not item["mac_conflict"]:
            names = {}
            for observation in vm_observations:
                name = (observation.data.get("hostname") or "").strip().rstrip(".")
                if name:
                    names.setdefault(normalized_hostname(name), name)
            if len(names) == 1:
                item["hostname"] = next(iter(names.values()))
                hostname_source = "vcenter"
        if not item["hostname"] and not item["mac_conflict"]:
            item["hostname"] = dhcp_hostname(obs, item["mac_address"], row.address)
            if item["hostname"]:
                hostname_source = "windows_dhcp"
        item["field_sources"] = {
            "hostname": hostname_source,
            "mac_address": "vcenter" if vm_mac else "gateway" if item["mac_address"] else "",
            "operating_system": "vcenter" if item["operating_system"] else "",
        }
        item["automatic_mac_address"] = item["mac_address"]
        # Apply managed overrides after identity selection; a display name is not DNS proof.
        for field in ("hostname", "operating_system", "mac_address"):
            if value := item["managed"][field].strip():
                item[field] = value
                item["field_sources"][field] = "manual"
        item["location"] = (
            getattr(sites.get(row.sub_site_id or row.site_id), "name", "")
            or item["location"]
            or getattr(sites.get(prefixes[row.vlan_id].site_id), "name", "")
        )
        item["last_observed_at"] = obs[0].observed_at.isoformat() if obs else None
        item["stale"] = bool(obs and not recent)
        item["sources"] = sorted({o.source for o in obs})
        virtual = virtual_connections(vm_observations)
        if include_options:
            from .jobs import connection_options

            item.update(connection_options(db, row, obs=vm_observations))
        item["sources"] = sorted(
            set(item["sources"])
            | ({"gateway"} if physical["gateway_evidence"] else set())
            | {c["source"] for c in physical["connections"]}
        )
        if virtual and not item["mac_conflict"]:
            item["cabinet"] = "Sanal"
            item["connection_type"] = "vcenter"
            item["connection_groups"] = []
            item["connected_device"] = item["connected_port"] = ""
            item["connection_reason"] = "Birden fazla VMware NIC/IP eşleşmesi" if len(virtual) != 1 else ""
            item["connection_ambiguous"] = len(virtual) != 1
            item["network"] = ""
            if len(virtual) == 1:
                vm = virtual[0]
                item.update(
                    connected_device=vm["switch_name"] or "VMware",
                    connected_port=vm["dvport"],
                    network=vm["network"],
                )
        item["address_locked"] = bool(obs)
        vlan = prefixes[row.vlan_id]
        item["vlan"] = f"VLAN-{vlan.vid} / {vlan.name}" if vlan else ""
        item["cidr"] = prefixes[row.vlan_id].cidr
        item["availability"] = ping_availability(obs)
        result.append(item)
    from .mac_cache import fallback

    legacy_rows = local_missing
    if legacy_rows:
        legacy = fallback(
            db,
            legacy_rows,
            [item for item in result if item["id"] not in stored],
            prefixes,
            network_evidence,
            scoped=scoped_networks,
        )
        values = {item["id"]: item for item in legacy}
        result = [values.get(item["id"], item) for item in result]
    from .teaming import display_members

    display_members(db, result)
    if not details:
        for item in result:
            item.pop("connections", None)
            item.pop("gateway_evidence", None)
    return result


def virtual_connections(obs):
    """Keep each VM/NIC backing together; never mix fields from unrelated guests."""
    found = {}
    for o in sorted(obs, key=lambda o: o.observed_at, reverse=True):
        d = o.data
        if o.source != "vcenter" or o.observed_at < now() - timedelta(hours=24) or not d.get("present", True):
            continue
        if not (d.get("vm_id") or d.get("dvport") or d.get("dvswitch")):
            continue
        key = (d.get("integration_id", o.source_key), d.get("vm_id"), d.get("nic_key"))
        if key not in found:
            found[key] = {
                "integration_id": d.get("integration_id"),
                "vm_id": d.get("vm_id", ""),
                "nic_key": d.get("nic_key", ""),
                "switch_name": d.get("dvswitch_name") or d.get("vswitch_name") or "",
                "network": d.get("network", ""),
                "dvport": d.get("dvport", ""),
            }
    return list(found.values())


def vlan_metadata(db, prefix):
    vlan = prefix
    site = db.get(m.Site, prefix.site_id) if prefix.site_id else None
    return {
        "cidr": prefix.cidr,
        "vlan": f"VLAN-{vlan.vid} / {vlan.name}" if vlan else "",
        "location": site.name if site else "",
    }


def vlan_addresses(db, prefix, offset=0, limit=100, allocated=False, *, active_only=False, details=True, descending=False):
    network = ipaddress.ip_network(prefix.cidr)
    if allocated or active_only:
        active = active_address_ids(db, {prefix.vrf_id}, cidr=prefix.cidr) if active_only else None
        query = address_subnet(
            db, select(m.IPAddress).where(m.IPAddress.vrf_id == prefix.vrf_id), prefix.cidr
        )
        rows = sorted(
            (
                r
                for r in db.scalars(query)
                if ipaddress.ip_address(r.address) in network and (active is None or r.id in active)
            ),
            key=lambda r: int(ipaddress.ip_address(r.address)),
            reverse=descending,
        )
        return {
            "items": enrich(db, rows[offset : offset + limit], details=details),
            "total": str(len(rows)),
            "offset": str(offset),
        }
    stop = min(offset + limit, network.num_addresses)
    addresses = [
        str(network[network.num_addresses - 1 - i if descending else i]) for i in range(offset, stop)
    ]
    rows = db.scalars(
        select(m.IPAddress).where(m.IPAddress.vrf_id == prefix.vrf_id, m.IPAddress.address.in_(addresses))
    ).all()
    mapped = {r["address"]: r for r in enrich(db, rows, details=details)}
    metadata = vlan_metadata(db, prefix)
    items = []
    for address in addresses:
        reserved = (
            network.version == 4
            and network.prefixlen < 31
            and ipaddress.ip_address(address) in (network.network_address, network.broadcast_address)
        )
        items.append(
            mapped.get(
                address,
                {
                    **metadata,
                    "address": address,
                    "vlan_id": prefix.id,
                    "vrf_id": prefix.vrf_id,
                    "status": "network" if reserved else "unassigned",
                    "sources": [],
                },
            )
        )
    return {"items": items, "total": str(network.num_addresses), "offset": str(offset)}


def identity_rank(observation):
    return {"dns": -1, "vcenter": 0, "windows_dhcp": 1}.get(observation.source, 6)


def identity_macs(obs):
    ranked = sorted(
        (
            o
            for o in obs
            if o.observed_at >= now() - timedelta(hours=24)
            and o.data.get("present", True)
            and normalized_mac(o.data.get("mac_address"))
        ),
        key=identity_rank,
    )
    if not ranked:
        return set()
    rank = identity_rank(ranked[0])
    return {normalized_mac(o.data.get("mac_address")) for o in ranked if identity_rank(o) == rank}
