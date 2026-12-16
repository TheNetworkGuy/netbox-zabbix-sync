# Site hosts

Creates and updates a Zabbix host for every NetBox site. It runs at the end of
each sync (`SYNC_END` hook).

A site host is defined entirely by `SITE_MAPPING`: its name, host groups,
templates, tags, usermacros and inventory. Site hosts have **no interfaces**,
so use templates whose items need none, such as trapper, calculated or
dependent items.

## Configuration

```py
extensions = {
    "extensions.site_hosts": {
        "SITE_FILTER": {"status": "active"},
        "SITE_MAPPING": {
            "groups": ["Sites", "Sites/{{ site.region.name }}"],
            "templates": ["Site Template"],
            "tags": {"site": "{{ site.name }}", "role": ["dummy", "site"]},
            "macros": {
                "{$SITE.ID}": "{{ site.id }}",
                "{$SITE.FACILITY}": {
                    "value": "{{ site.facility }}",
                    "description": "Facility",
                },
            },
            "inventory": {
                "location_lat": "{{ site.latitude }}",
                "location_lon": "{{ site.longitude }}",
            },
        },
    }
}
```

| Setting             | Default | Description |
| ------------------- | ------- | ----------- |
| `SYNC_SITES`        | `True`  | Turns the site hosts on or off. |
| `SITE_FILTER`       | `{}`    | Filter for the NetBox sites, like `nb_device_filter`. |
| `SITE_MAPPING`      | see below | How a site becomes a Zabbix host. Merged on top of the default mapping, key by key. |
| `CREATE_HOSTGROUPS` | `True`  | Create host groups that do not exist in Zabbix yet. |
| `INVENTORY_MODE`    | `"automatic"` | Inventory mode of the site hosts: `disabled`, `manual` or `automatic`. With `disabled`, the `inventory` of the mapping is ignored. |

### Site mapping

Every string in the mapping, dictionary keys included, is a Jinja2 template. It
is rendered with `site` (the NetBox site) and `nb` (the NetBox API, e.g.
`{{ nb.dcim.devices.count(site_id=site.id) }}`), and has the same filters as
config context rendering.

| Key         | Default           | Description |
| ----------- | ----------------- | ----------- |
| `host`      | `{{ site.slug }}` | Technical host name. Must be unique in Zabbix. |
| `name`      | `{{ site.name }}` | Visible name. Falls back to `host` when empty. |
| `groups`    | `["Sites"]`       | Host group or list of host groups. Empty parts of a nested group are dropped, so a site without a region gets `Sites` rather than `Sites/`. |
| `templates` |                   | Template name or list of template names. |
| `tags`      |                   | `{tag: value}`. A list of values creates the tag once per value. |
| `macros`    |                   | `{macro: value}`, or `{macro: {"value": ..., "type": "text\|secret\|vault", "description": ...}}`. |
| `inventory` |                   | `{inventory field: value}`. Not set when `INVENTORY_MODE` is `disabled`. In `automatic` mode, do not map fields that template items populate: Zabbix overwrites them, and the next sync sets them back. |

A site whose mapping fails to render, or names a template or host group that
does not exist (and is not created), is skipped with a log message.

## How hosts are synced

A site is linked to its Zabbix host by the technical host name. Every run, the
host of each site is created when it does not exist, and otherwise updated with
only the fields that differ: visible name, host groups, templates, tags,
usermacros, inventory mode and inventory. Templates that are no longer in the mapping are
unlinked and cleared.

Only the hosts of the synced sites are touched: removing a site, or filtering
it out, leaves its Zabbix host alone.

Zabbix never returns the value of a secret macro, so a changed secret value is
only sent along when something else about the macros changes too.
