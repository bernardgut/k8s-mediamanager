<div align="center">

# k8s-mediamanager

_An all-in-one Opiniated Kubernetes media manager helm chart built with security in mind._

</div>

<div align="center">

![GitHub Repo stars](https://img.shields.io/github/stars/bernardgut/k8s-mediamanager?style=for-the-badge)
![GitHub forks](https://img.shields.io/github/forks/bernardgut/k8s-mediamanager?style=for-the-badge)
![GitHub Actions Workflow Status](https://img.shields.io/github/actions/workflow/status/bernardgut/k8s-mediamanager/release.yaml?style=for-the-badge)
![GitHub Release](https://img.shields.io/github/v/release/bernardgut/k8s-mediamanager?style=for-the-badge)
</div>

Allows you to create a fully working and complete media manager on #kubernetes, respecting the latest [security best practices](https://github.com/kubernetes-sigs/kubebuilder/discussions/2840): 
- Rootless containers
- Enforce strict *pod-level* `podSecurityContext` for all pods at the runtime level: 
    ```
    securityContext:
        runAsNonRoot: true
        runAsUser: {{ .Values.global.puid }}
        runAsGroup: {{ .Values.global.pgid }}
        fsGroup: {{ .Values.global.pgid }}
        seccompProfile:
          type: RuntimeDefault
    ```

- Enforce strict *container-level* `securityContext` with all capabilites dropped and no priviledge escalation:
    ```
    securityContext:
        allowPrivilegeEscalation: false
        capabilities:
            drop:
            - ALL
    ```
- All public endpoints require authentication, support SSL termination at ingress through CNI anotations (TLS-ACME). -- *No* insecure `nodePort` endpoints.
- All pods runnning dedicated serviceAccount (no access to the k8s API from pods)
- Metrics endpoints and monitoring enabled by default for all apps

The goal of this project is to support [semantically versioned](https://semver.org/), [rootless](https://rootlesscontaine.rs/), and [multiple architecture](https://www.docker.com/blog/multi-arch-build-and-images-the-simple-way/) containers for various applications. Most container images come from [home-operations](https://github.com/home-operations/containers), the others from the projects themselves. If you have questions regarding an image, ask there.

Currently based on:

- [Plex Media Server](https://www.plex.tv/ "Plex Media Server") - A complete and fully funtional mediaserver that allows
you to render in a webUI your movies, TV Series, podcasts, video streams.

- [Tautulli](https://github.com/Tautulli/Tautulli "Tautulli") - A Python based monitoring and tracking tool for Plex Media Server. Mounted as sidecar container to plex.

- [Sonarr](https://sonarr.tv/ "Sonarr") - A TV series and show tracker, that allows the integration with download managers
for searching and retrieving TV Series, organizing them, schedule notifications when an episode comes up and much more.

- [Radarr](https://radarr.video/ "Radarr") - The same a **Sonarr**, but for movies!

- [Lidarr](https://github.com/Lidarr/Lidarr "Lidarr") - Looks and smells like Sonarr but made for music.

- [Exportarr](https://github.com/onedr0p/exportarr "Exportarr") - AIO Prometheus Exporter for Sabnzbd, Bazarr, Prowlarr, Lidarr, Readarr, Radarr, and Sonarr. Mounted as sidecar container to the aformentionned.

- [Prowlarr](https://github.com/Prowlarr/Prowlarr "Prowlarr") - An indexer manager/proxy built on the popular \*arr .net/reactjs base stack to integrate with your various PVR apps. Prowlarr supports management of both Torrent Trackers and Usenet Indexers.

- [Filesolverr](https://github.com/FlareSolverr/FlareSolverr "Filesolverr") -  Proxy server for prowlarr to bypass Cloudflare protection. Mounted as sidecar container to Prowlarr

- [Transmission](https://transmissionbt.com/ "Transmission") - A fast, easy and reliable torrent client.

- [Cleanuparr](https://github.com/Cleanuparr/Cleanuparr "Cleanuparr") - Removes failed, stalled and malicious downloads from the \*arr queues and the torrent client. Disabled by default.

- [Bindery](https://github.com/vavallee/bindery "Bindery") - Follows authors, and finds, downloads and files their ebooks and audiobooks. Disabled by default.

- [BookOrbit](https://github.com/bookorbit/bookorbit "BookOrbit") - Library, reader and player for ebooks, audiobooks and comics. Needs a PostgreSQL database. Disabled by default.

Each of the components can be **enabled** or **disabled** if you already have something in place in your environment.

**Pull requests to add support for more are welcome**

## Requirements
- Kubernetes 1.25+, tested on 1.30.5. The settings jobs of Bindery and BookOrbit need 1.26+: an older version ignores their `podFailurePolicy` and repeats a refused sign-in until the account is locked.
- A CSI supporting `ReadWriteMany` accessmode for the media library. Tested with [nfs-ganesha-server-and-external-provisioner](https://github.com/kubernetes-sigs/nfs-ganesha-server-and-external-provisioner?tab=readme-ov-file)
- A CNI supporting LoadBalancer services. We strongly recommend Cilium, Although not recommended, You can also edit your `values.yaml` to use `nodePorts` otherwise.
- Cilium 1.19 or newer for the network policies: an older version reads `**.` in a host pattern as one label, which cuts Plex off
  from its message service, and Plex then refuses to scan music.
- OPTIONAL: A TLS-ACME cluster-issuer. Although optional, we strongly recommend you setup `letsencrypt` on your cluster for production deployments (public endpoints).
- OPTIONAL: A `kube-prometheus-stack` instance in order to enable monitoring/alerting
- OPTIONAL: A PostgreSQL 16+ server in the cluster with the `vector` extension, only for BookOrbit


## Deployment

[Helm](https://helm.sh) must be installed to use the charts.  Please refer to
Helm's [documentation](https://helm.sh/docs) to get started.

Once Helm has been set up correctly, add the repo as follows:
  
    helm repo add k8s-mediamanager https://bernardgut.github.io/k8s-mediamanager

If you had already added this repo earlier, run `helm repo update` to retrieve
the latest versions of the packages.  You can then run `helm search repo
k8s-mediamanager` to see the charts.

To install the k8s-mediamanager chart:

    helm upgrade --install -n <namespace> -f values.yaml kmm k8s-mediamanager/k8s-mediamanager --create-namespace

To uninstall the chart:

    helm delete -n <namespace> kmm

To upgrade all components of the chart simply run `helm repo update` and run the installation command again.

A minimal `values.yaml`. It needs two Gateways of the [Gateway API](https://gateway-api.sigs.k8s.io/) that exist already and end
TLS, one for your own network and one for the internet:

```yaml
global:
  timezone: Europe/Paris

# One ReadWriteMany volume for all libraries and downloads. The chart creates the claim; to use one of yours, give its
# name in existingClaim instead of size and class.
sharedStorage:
  existingClaim: ""
  storageClassName: nfs
  size: 5Ti

gateway:
  restricted:                        # the *arr apps and qBittorrent
    enabled: true
    name: internal-gateway
    namespace: gateways
    hostname: services.example.com
  public:                            # Plex
    enabled: true
    name: external-gateway
    namespace: gateways
    hostname: plex.example.com

# Volumes for the settings of the apps: any ReadWriteOnce storage class, or leave it out for the default class.
plex:
  claim: claim-xxxxxxxxxxxxxxxxxxxx  # from https://plex.tv/claim, valid for four minutes
  persistence: {storageClassName: standard}

# One key per app, each made with: openssl rand -hex 16
prowlarr:
  apiKey: "CHANGEME-generate-a-random-32char-hex-key"
  persistence: {storageClassName: standard}
sonarr:
  apiKey: "CHANGEME-generate-a-random-32char-hex-key"
  persistence: {storageClassName: standard}
radarr:
  apiKey: "CHANGEME-generate-a-random-32char-hex-key"
  persistence: {storageClassName: standard}
lidarr:
  apiKey: "CHANGEME-generate-a-random-32char-hex-key"
  persistence: {storageClassName: standard}

qbittorrent:
  persistence: {storageClassName: standard}
  config:
    auth: {username: admin, password: CHANGEME}
```

Keys and passwords can come from Secrets instead: see
"[Lidarr: key and login from a Secret](#lidarr-key-and-login-from-a-secret)", which holds for all \*arr apps, and
"[qBittorrent: managed configuration](#qbittorrent-managed-configuration)".

See the chart [values.yaml](charts/k8s-mediamanager/values.yaml) for more details on available parameters.

If you already have pre-existing volumes you can patch them using the `helm-adopt.sh` script to avoid having the 
`error : resources already exist` issue when running the install script

## Usage

With these values the apps answer at:

| Address | App |
|---|---|
| `https://services.example.com/sonarr`, `/radarr`, `/lidarr`, `/prowlarr` | the \*arr apps |
| `https://services.example.com/` | qBittorrent |
| `https://plex.example.com/` | Plex |

Other torrent clients reach qBittorrent through a Service of type `LoadBalancer`. Its address, for a port forwarding in your
router, is the `EXTERNAL-IP` of `kubectl get service -n <namespace> kmm-k8s-mediamanager-torrent`. Without it qBittorrent only
connects outwards; `qbittorrent.service.peer.enabled: false` leaves the Service out.

## Changing the configuration of services

**Sonarr, Radarr, Prowlarr and Lidarr start without a login. Open each of them once and set one,** or take the key and the login page
from a Secret: "[Lidarr: key and login from a Secret](#lidarr-key-and-login-from-a-secret)", which holds for all four.

Their other settings are made on their own pages and live in their config volumes. The chart keeps these as code:
[qBittorrent](#qbittorrent-managed-configuration), [Cleanuparr](#cleanuparr-settings-as-code),
[Bindery and BookOrbit](#books-settings-as-code), and Lidarr with the Plex music library through [arr-sync](#arr-sync).

A few values work the same way in several apps:

- `<app>.logLevel` of Sonarr, Radarr, Prowlarr and Lidarr, by default `info`. `debug` and `trace` log every request.
- `<app>.extraEnv`: more environment variables, written as in a pod. The \*arr apps read what stands in their
  `config.xml` from such variables too, for example `SONARR__LOG__LEVEL`.
- `<app>.extraVolumes` and `<app>.extraVolumeMounts`: the names `tmp`, and in Plex also `run` and `plex-transcode`, are
  taken.
- `plex.transcode`: a scratch volume at `/transcode`. Choose this folder in Plex under *Transcoder*, or Plex writes into
  its config volume. With `medium: Memory` it counts towards Plex's memory limit; a pod that exceeds `sizeLimit` is
  evicted.
- `prowlarr.flaresolverr`: a second container that opens pages behind Cloudflare's check for Prowlarr. Add it there
  under *Indexers* as a proxy with the address `http://localhost:8191` and a tag, and give the tag to the indexers that
  need it. Without such an indexer, switch it off: it holds a browser.
- `qbittorrent.service.peer` of type `LoadBalancer` keeps the peers' own addresses (`externalTrafficPolicy: Local`), so
  only the node that runs qBittorrent answers for it.
- `global.revisionHistoryLimit`: how many old ReplicaSets each Deployment keeps, by default 2. An old ReplicaSet also
  keeps what was in the pod template then, for example a key.

## Plex: secure connections

TLS terminates at the Gateway (HTTPRoute); the gateway→pod hop and the kubelet
probes are plain HTTP. Setting **Settings → Network → Secure connections =
Required** in the Plex web UI therefore breaks both gateway access and the
probes (Plex refuses non-TLS from non-loopback sources; `secureConnections="0"`
persists in `Preferences.xml` on the config PVC).

Since chart 2.3.0 this cannot brick the pod anymore:

- `plex.preferences` values are re-applied on **every boot** via the
  `home-operations/plex` entrypoint (`PLEX_PREFERENCE_<n>` → `setPref`), pinning
  `secureConnections: "1"` (Preferred). A UI flip to Required only lasts until
  the next restart.
- startup/liveness probes are TCP (process-alive only): an app-level misconfig
  degrades the pod to NotReady, it is never kill-looped. Readiness stays HTTP
  `/identity` — the same hop the gateway uses (`plex.probes.readinessScheme`
  can be set to `HTTPS` for setups that genuinely run Required end-to-end).

Preferred is not a client-facing downgrade: Plex apps and app.plex.tv keep
end-to-end TLS via `*.plex.direct`, and browser users get TLS at the gateway.

## Plex: read-only media

`plex.mediaReadOnly: true` mounts `/tv`, `/movies`, `/music` and the
`plex.extraLibraries` read-only.
Deleting media from the Plex UI then fails; set
`plex.preferences.allowMediaDeletion: "0"` to remove the option. Optimized
versions stored in the library folders cannot be created either.

## qBittorrent: managed configuration

`qBittorrent.conf` and `categories.json` are rendered by the chart and rewritten
on every pod start, so WebUI changes do not persist. The file uses the qBittorrent
5.3 settings layout (`[WebUI]` group, `MigrationVersion=12`); the chart refuses an
image tag older than 5.3.0.

**WebUI credential.** The init container (`global.pythonImage`) derives
`[WebUI] Password_PBKDF2` from a Secret at every start and writes `[WebUI] APIKey`
when the Secret holds one; nothing is carried over from the previous file, and the
pod does not start without a usable password.

| Value | Default | Meaning |
|---|---|---|
| `qbittorrent.config.auth.existingSecret` | `""` | Secret with the WebUI password and an optional API key (`qbt_` + 28 letters or digits). Empty: the chart renders `<fullname>-qbittorrent-auth` from `qbittorrent.config.auth.password` |
| `qbittorrent.config.auth.existingSecretKeys.password` / `.apiKey` | `webui_password` / `api_key` | Key names in that Secret |
| `global.credentialsRevision` | `"0"` | Bump it after changing a credential in its Secret: the pods read Secrets at start only. It also starts the [settings jobs](#books-settings-as-code) of Bindery and BookOrbit |

Create the Secret without putting the value on a command line, e.g.
`kubectl create secret generic my-qbittorrent --from-file=webui_password=/dev/stdin`
with the password on standard input. \*arr download clients can use the API key
instead of the username and password.

| Value | Default | qBittorrent setting |
|---|---|---|
| `qbittorrent.config.peerDiscovery.dht` / `.pex` / `.lsd` | `true` | `Session\DHTEnabled` / `PeXEnabled` / `LSDEnabled` |
| `qbittorrent.config.shareLimits.ratio` | `2` | `Session\GlobalMaxRatio` |
| `qbittorrent.config.shareLimits.seedingMinutes` | `4320` | `Session\GlobalMaxSeedingMinutes` |
| `qbittorrent.config.shareLimits.inactiveSeedingMinutes` | `1440` | `Session\GlobalMaxInactiveSeedingMinutes` |

The first share limit reached stops the torrent (`ShareLimitAction=Stop`); \*arr
apps with *Remove Completed* on then remove it once imported, except torrents
moved to a post-import category, which the apps never remove. `-1` disables a
limit. Queued torrents accrue no seeding time, so only the inactive limit stops
them.

Categories follow the enabled apps: `radarr` and `radarr-imported`, `tv-sonarr`
and `tv-sonarr-imported`, `lidarr`, `books` and `audiobooks` (Bindery), `manga-job`;
`qbittorrent.extraCategories` adds more. Use the same names for the
download-client categories in each \*arr app. With library volumes, each per-app
category saves on its app's volume and an extra category on its `volume` (see
Library volumes). The two book categories and `manga-job` have limits of their own, which
delete the torrent together with its files (see [Seeding and space](#seeding-and-space)).

With `lidarr.seeding: false` a music download stops as soon as it is complete, so it uploads nothing afterwards. While it
loads, qBittorrent still gives to others what it has. Lidarr removes the stopped torrent when
`shareLimits.inactiveSeedingMinutes` have passed, so that limit must be 0 or more. A seed ratio that an indexer has in
Lidarr wins over this switch, a seed time does not, and a torrent with *Force Start* never stops. Do not use it with
trackers that ask you to seed.

## \*arr apps: shutdown and startup

`<app>.terminationGracePeriodSeconds` (sonarr, radarr, lidarr, prowlarr; default
`120`) exceeds the .NET host shutdown timeout, so the apps exit on their own
instead of being killed. A startup probe gives database migrations 5 minutes
before the liveness probe applies.

The apps do not wait for an import in progress when they stop. Unless
`dataMountPath` puts the downloads and the library on one mount, an import is
a copy, and a stop mid-copy leaves a truncated file: roll these pods only
while the import queue is idle.

## \*arr apps: hardlinked imports (single `/data` mount)

`<app>.mediaSubPaths` mounts each sub-path of the shared volume on its own
(`/downloads`, `/tv`, ...). The kernel refuses hardlinks and renames across
mounts, so with these mounts alone no import is a hardlink, even with *Use
Hardlinks instead of Copy* on: it is a full copy, stored twice while the
torrent seeds, or at best a reflink clone where the app's runtime and the
filesystem support one.

`<app>.dataMountPath` (sonarr, radarr, lidarr; empty by default) also mounts
the whole volume at the given path, e.g. `/data`. Root folders and download
paths under it share one mount, so an import is a hardlink while the torrent
seeds and a rename otherwise. This is not for a Lidarr that writes tags, see
[Volumes: copies instead of hardlinks](#volumes-copies-instead-of-hardlinks). To move an existing install with the default
sub-paths, keeping the old mounts until the last step:

1. Set `dataMountPath: /data`. Only the \*arr pods restart.
2. In each app, add the root folder `/data/media/<tv|movies|music>` and move
   every series, movie or artist to it without moving files. Point import
   lists and Radarr collections at it too.
   **Warning:** while both mounts exist, the old and new folder are the same
   directory. If the app is told to move files, it treats the source as an
   existing target, deletes it, and the files are lost.
3. Add a remote path mapping in each app: host = the download client's host,
   remote path `/downloads/`, local path `/data/downloads/`.
4. Point the recycle bin at a folder under the data mount, outside the root
   folders (e.g. `/data/recycle/tv/`). The folder must already exist.
5. If the app notifies Plex, map `/data/media/<tv|movies|music>` to Plex's
   `/<tv|movies|music>` in the connection's path mapping.
6. Remove the old root folders, then set `mediaSubPaths: []`.

The download client and Plex keep their own mounts.

## Library volumes (`dataVolumes`)

A data volume is `media` (the `sharedStorage` claim) or a `dataVolumes` key. `media` holds every library by default.
`dataVolumes` adds library volumes, each an existing claim laid out like `sharedStorage.subPaths` (by default
`media/<library>` and `downloads/`, plus the app's recycle bin), so a large library can live on its own volume, node
or pool while imports stay hardlinks:

```yaml
dataVolumes:
  movies:
    existingClaim: my-movies
radarr:
  dataMountPath: /data
  dataVolume: movies
  mediaSubPaths: []
plex:
  libraryVolumes:
    movies: movies
```

| Value | Effect |
|---|---|
| `dataVolumes.<name>.existingClaim` | a library volume; pods mount it as `media-<name>` |
| `<app>.dataVolume` (sonarr, radarr, lidarr, bindery, manga) | the volume at `dataMountPath` and of the app's qBittorrent categories (default `media`) |
| `<app>.extraDataMounts` (sonarr, radarr, lidarr) | more whole volumes, e.g. `[{volume: anime, mountPath: /data-anime}]` for a second root folder |
| `<app>.mediaSubPaths[].volume` (sonarr, radarr, lidarr, bookorbit) | the volume of a sub-path mount (default `media`) |
| `plex.libraryVolumes.<movies\|tv\|music>` | the volume behind `/movies`, `/tv`, `/music`; the paths do not change |
| `plex.extraLibraries` | more library mounts, e.g. `[{mountPath: /anime, volume: anime, subPath: media/tv}]`, added to a library as a second folder |
| `qbittorrent.extraCategories` | more categories, each with its volume and the app whose download client uses it, e.g. `[{name: tv-anime, volume: anime, app: sonarr}, {name: tv-anime-imported, volume: anime, app: sonarr}]` |

qBittorrent mounts the `sharedStorage.subPaths.downloads` folder of every data volume a category saves on:
`/downloads` for `media`, `/downloads-<name>` for the others. Once `dataVolumes` is non-empty, every per-app
category saves on its app's `dataVolume` and an extra category on its `volume`, with explicit paths (save path
`/downloads-<name>`, incomplete files in `/downloads-<name>/temp`), and the chart sets
`Session\UseCategoryPathsInManualMode` and `Session\DisableAutoTMMByDefault`, so a torrent downloads, completes and
is imported inside one volume. Torrents keep their save path; one in Automatic Torrent Management would be moved to
its category's new path, so switch such torrents to manual mode first. Give a second download client both of its
categories: the managed `categories.json` drops a category created at runtime at the next restart.

Bindery imports like the \*arr apps, but always through one mount: its whole `dataVolume` at `bindery.dataMountPath`
(default `/data`). It files books into `sharedStorage.subPaths.books`, and BookOrbit shows them instead of Plex. See
[Books, audiobooks and comics](#books-audiobooks-and-comics) for the folders both need and a values example.

The chart refuses values that would break this:

- an unknown volume, or a volume reference that is not a quoted string;
- a library an app imports into, whole or as a sub-path mount below the library folder (a sub-path entry without
  `subPath` mounts its whole volume), on a volume no Plex mount shows (`plex.libraryVolumes` or `plex.extraLibraries`);
- while BookOrbit is enabled, a `bindery.dataVolume`, `manga.dataVolume` or `comics.dataVolume` whose library folder no
  `bookorbit.mediaSubPaths` entry shows, and a BookOrbit mount that shows a downloads folder, because BookOrbit writes
  into the files it sees;
- an extra data mount of the app's own `dataVolume`, or of one volume twice; an extra category without an enabled
  `app`;
- nested data mounts, a Plex extra library overlapping another library mount, a category name used twice, one claim
  behind two data volumes;
- in qBittorrent, an extra mount at exactly `/downloads`;
- in an app's or Plex's `extraVolumeMounts`, a `media-<name>` entry that the pod's own `extraVolumes` do not define
  (`media` itself keeps the shared volume and counts as a mount of it).

Once `dataVolumes` is non-empty, it also refuses:

- an app that cannot see the downloads folder of its `dataVolume` (one of its mounts must contain it, usually
  `dataMountPath`), an extra data mount without an extra category of that app on its volume (another app's category
  would import by copy), and an extra category whose app does not see its downloads folder; these three only while
  qBittorrent is enabled;
- in qBittorrent, an extra mount at `/downloads/` or at or below `/downloads-<name>` of a `dataVolumes` key, or one
  naming a data volume no category saves on;
- Transmission next to an \*arr app on another volume (it only downloads to `media`; Bindery never uses it), and a
  `dataVolumes` claim or the shared claim in an enabled component's `extraVolumes`.

The chart sets Bindery's paths itself. In each \*arr app, set a root folder under the volume's mount
(`/data/media/movies`), a remote path mapping from the category path to the app's mount (`/downloads-movies/` →
`/data/downloads/`), and the recycle bin on the same volume. An app
has one recycle bin: with an extra data mount, the files it deletes or replaces on the other volume are copied into
the bin's volume. For an extra data mount, add a second download client whose categories save on that volume, tagged
so that only the series in that root folder use it, and enable and disable the two clients together: an app only
considers enabled clients and sends a tagged series to an untagged one when no client with its tag is enabled, which
makes the import a cross-volume copy. Tagging the first client too (for example through an auto-tagging rule for every
series outside the extra root folder) makes such a grab fail instead.

A `ReadWriteOnce` claim attaches to one node at a time: every pod that mounts it (the app, qBittorrent, Plex or
BookOrbit) must run on that node, held there by its `nodeSelector` or by a config volume bound to that node.

To move an existing library:

1. Optionally copy `media/<library>` and its recycle bin to the new volume at the same relative paths while the app
   still runs.
2. Stop the app's grabs (disable its download clients) and turn off its recycle-bin cleanup until the old copy is
   deleted.
3. Empty the app's qBittorrent categories, checked in qBittorrent itself (a disabled client empties the app's queue):
   import or remove every torrent, since one left in the old downloads folder is unreachable after the mapping change.
4. Stop the app, copy again with deletion of extras inside those folders (for example `rsync --delete`), and verify
   the copy.
5. Set the values above and upgrade, update the remote path mapping, and check the app's library (no missing files)
   and Plex.
6. Enable the download clients again, delete the old copy, and restore the recycle-bin cleanup.

Upgrading to 2.10.0: a pod with no media mount (by default Prowlarr) no longer mounts the shared claim; with
`sharedStorage.existingClaim` empty, the pods use the claim the chart creates; `sharedStorage.labels` merge into the
claim's labels.

Upgrading to 2.11.0: while Radarr, Sonarr and Lidarr were all off, the network policy of Prowlarr admitted every source,
and without Cleanuparr that of qBittorrent did too. Both now admit only the gateway and the pods of their own namespace.
A client in another namespace, or one that comes through a `NodePort`, needs a `CiliumNetworkPolicy` of its own.

Upgrading to 2.22.0: nothing to do. When Plex does not know all files of an album, arr-sync in mode `apply` lets Plex read
the folder again and reports only what is still missing. Plex drops a request for a folder that it is just reading, so it
can miss songs when several albums are imported at the same time. The comparison now looks at the names of the files, not
only at their number, so it also finds an upgrade that Plex has missed.

Upgrading to 2.21.0: nothing to do. arr-sync now waits 15 seconds between two searches, because public trackers refuse
after a few quick ones, and up to a quarter of an hour in all for an indexer that has just failed; then it goes on with
the others. Before, such a failure ended the searches of the day. In runs of five or more every fifth search is for a lossy album, and an album that `arrSync.importRefused` imports without
its vinyl disc loses its bookmark. New: search sources as code (`prowlarr.definitions` and
`arrSync.apps.prowlarr.indexer`), described under [arr-sync](#arr-sync).

Upgrading to 2.20.1: with `bookRequests.originals` or `originalOnly` the requests helper now asks Wikidata first, because
Open Library keeps many translations as works of their own that do not name the original. Its network policy allows the
new host.

Upgrading to 2.20.0: new and off by default, `bookRequests.originalOnly`: languages that everybody reads, whose books come
in the original only ([requests](#books-requests)).

Upgrading to 2.19.0: nothing to do. New and off by default: arr-sync can import an album that Lidarr has refused although
its songs are right (`arrSync.importRefused`, see [arr-sync](#arr-sync)). Its look at stuck downloads on Tuesdays now comes
after the searches.

Upgrading to 2.18.0: arr-sync empties Plex's trash up to a week later while a playlist shows a deleted file, because the
entry of the playlist would go with it. New and off by default: a job that fetches
[single songs](#songs-single-songs-and-playlists) and keeps playlists in Plex (`songs.enabled`), and `lidarr.seeding: false`,
which [stops music downloads](#qbittorrent-managed-configuration) when they are complete.

Upgrading to 2.17.0: the manga job can fetch the Japanese volumes of a series too (`original` in `manga.series`, see
[Manga](#manga)). With such a series it runs in qBittorrent's image, and it may use 1 GiB of memory; if you set
`manga.resources` yourself or upgrade with `--reuse-values`, raise its limit to that. In the library *Manga* the folder
now names the series, as in *Comics*; volumes that are there already keep theirs until you press *Apply rules to
existing books* in the settings of the library. New and off by default, `bookRequests.originals`: a requested book that
was not written in English comes in the original and in English ([requests](#books-requests)). A request whose title
Open Library lacks is now also looked up at Google Books and Hardcover, if Bindery has a key for them.

Upgrading to 2.16.1: in the library *Comics*, the folder now names the series and no longer the file, because some files
name only the franchise. Comics that are there already keep theirs until you press *Apply rules to existing books* in the
settings of the library.

Upgrading to 2.16.0: the manga job begins at most two new series in one run (`manga.newPerRun`). New and off by default: a
job that fetches [US comics](#us-comics) (`comics.enabled`).

Upgrading to 2.15.2: BookOrbit scans its libraries every 15 minutes and no longer watches their folders, because it
missed files that arrived while it read others.

Upgrading to 2.15.1:

- New and off by default: a job that fetches new volumes of [manga](#manga) (`manga.enabled`).
- Covers of Open Library come from servers of the Internet Archive in Canada too. If you have a list of your own in
  `bindery.networkPolicy.egressFQDNs` or `bookorbit.networkPolicy.egressFQDNs`, add `*.ca.archive.org`.
- In the library *Books*, author, title and year now come from Bindery's folders and no longer from the file, which often
  names a wrong author. Entries that are there already keep theirs until you press *Apply rules to existing books* in
  the settings of the library.

Upgrading to 2.14.0:

- Bindery 1.58.0 and BookOrbit 3.14.0 change their databases for good. Before the upgrade, stop both apps, dump
  BookOrbit's database and snapshot both volumes ([how](#upgrading-bindery-and-bookorbit)). BookOrbit 3.13.0 and older
  can spoil the text of a PDF when they write metadata into it; 3.14.0 no longer does, but does not mend such files.
- The settings jobs of both apps now fail when something is broken that no setting can mend: an add-on that does not
  answer, a download client whose categories or paths are wrong, a token that Hardcover rejects. They still write
  everything else.
- A single book added in Bindery is now searched again until it is found (`author.monitor_on_book_add`). For authors who
  are there already, see [below](#books-audiobooks-and-comics).
- BookOrbit's daily run also has older books looked up again (`bookorbit.config.refreshAllBooksDays`). Lock what must
  stay.
- In *Own Books*, a `metadata.opf` beside a book now wins over what the file says about itself.
- Each Deployment keeps two old ReplicaSets instead of ten (`global.revisionHistoryLimit`). `helm rollback` does not
  need them.
- With `global.prometheusRule.enabled` there is a new alert, `KmmRestarts`.

## Books, audiobooks and comics

Two apps, both disabled by default. Each also works without the other:

| App | What it does | What it owns |
|---|---|---|
| Bindery, at `<gateway.restricted.hostname>/bindery` | follows authors; finds, downloads and files ebooks and audiobooks | the folder `media/books`: nothing else adds, renames or removes books there |
| BookOrbit, at `<bookorbit.ingress.hostname>` | the library people use: reader, audiobook player and downloads, for ebooks, audiobooks and comics | the metadata of every book, also inside the files, and the libraries that Bindery does not fill: `media/own-books` and `media/comics/us`, `/manga` and `/bd` |

With BookOrbit come two small add-ons that fetch metadata for manga (MangaBaka) and from the French national library
(BnF); `bookorbit.metadataProviders.<name>.enabled: false` leaves one out.

The way of a book:

1. You add a book or follow an author in Bindery. Following fetches only books still to be published
   (`author.default_monitor_mode: future`); the Add dialog offers more.
2. Every 12 hours, or at once with *Automatic search* on the book's page, Bindery searches the indexers of this
   chart's Prowlarr and hands the best release to qBittorrent, in the category `books` or `audiobooks`. That holds for
   a single book too, because Bindery then follows its author without fetching anything else
   (`author.monitor_on_book_add`). **Warning:** it searches only once for a book whose author Bindery already had
   without following them, as after an upgrade from a chart without that setting. Set such an author to monitored, and
   *Monitor newly discovered books* to *Don't add them*.
3. When the download is complete and holds the right book, Bindery hardlinks it to
   `media/books/<Author>/<Title (Year)>/`. The ebook and the audiobook of a title share that folder.
4. BookOrbit finds the book within 15 minutes. It takes author, title and year from the folder, the rest from the file,
   and looks up what is missing. The next daily run of the settings job looks it up again and writes the metadata into
   the file (EPUB, PDF, CBZ and CB7, not audio).
5. After 7 days of seeding qBittorrent deletes the download. The library keeps the book.

Bindery does not fetch comics. New volumes of a manga and new issues of [US comics](#us-comics) can
[come by themselves](#manga); add the other comics, and books you already have, [by hand](#adding-files-by-hand). With
[`bookRequests`](#books-requests), people can also ask for a book in BookOrbit instead of adding it in Bindery.

### What must exist first

**qBittorrent and Prowlarr of this chart**, for Bindery. The settings job connects it to these two, and its network
policy reaches no others. With Transmission instead, Bindery finds books but cannot fetch them.

**Local or block storage** for BookOrbit. Its makers support NFS, SMB and other network filesystems only for read-only
libraries, and this chart lets it write. On such a volume it also overlooks what another machine drops in, until the
next scan or restart. If your shared volume is one of these, give the books
[a volume of their own](#values-for-one-extra-volume).

**Folders**, in the top folder of the volume and owned by `global.puid:global.pgid`. As root:

```sh
install -d -o 1000 -g 1000 downloads media media/books media/own-books media/dock \
  media/comics media/comics/us media/comics/manga media/comics/bd
```

**A hostname for BookOrbit** on the restricted gateway, with HTTPS (see [Gateway listeners](#gateway-listeners)).

**A database for BookOrbit**: PostgreSQL 16 or newer, running in the cluster. As a superuser:

```sql
CREATE ROLE bookorbit LOGIN;
CREATE DATABASE bookorbit OWNER bookorbit TEMPLATE template0
  ENCODING 'UTF8' LC_COLLATE 'C' LC_CTYPE 'C.UTF-8';
\connect bookorbit
CREATE EXTENSION "uuid-ossp";
CREATE EXTENSION pg_trgm;
CREATE EXTENSION unaccent;
CREATE EXTENSION vector;
SELECT lower('É') = 'é';
```

- The last line must answer `t`. With `LC_CTYPE 'C'` it does not, and BookOrbit loses authors such as Émile Zola
  without an error. The locale of a database cannot be changed later.
- Connect directly, not through PgBouncer: it refuses the `statement_timeout` that BookOrbit sends when it connects.
  BookOrbit opens up to 24 connections; a connection limit on the role must leave room for them.
- `bookorbit.database.podLabels` must match the PostgreSQL pods, because the network policy opens the database by
  their labels. In the chart's own namespace they must include the pods' `app` label.
- `bookorbit.database.sslMode`: empty or `disable` sends plain text, and `no-verify` encrypts without a look at the
  certificate. `prefer`, `require`, `verify-ca` and `verify-full` encrypt and all check it.

**Secrets**, each value on a single line:

| Value | Key | Content |
|---|---|---|
| `bindery.existingSecret` | `admin_password` | 8 characters or more |
| `bookorbit.existingSecret` | `jwt_secret` | signs the sign-in tokens; 16 characters or more |
| | `setup_token` | any text. BookOrbit does not start without it, and only an empty instance asks for it |
| | `admin_password` | 8 characters or more, with a digit, a capital and a small letter |
| `bookorbit.database.existingSecret` | `password` | the password of the database role |
| `bookRequests.existingSecret` | `bindery_password`, `bookorbit_password` | only for [requests](#books-requests): 8 characters or more, the second with a digit, a capital and a small letter |
| `prowlarr.existingSecret` | `api_key` | the API key Prowlarr uses. Leave the value empty if `prowlarr.auth.existingSecret` is set, because that Secret then counts here too, or if `prowlarr.apiKey` is set: the chart then renders this Secret itself |
| `bindery.config.metadataSecret`, `bookorbit.config.metadataSecret` | `hardcover_token`, `google_books_api_key`; BookOrbit also `comicvine_api_key` | optional, and one Secret can serve both. A source without its key stays off. The Hardcover token needs the permissions `read:catalog` and `read:me:content`; without the second, BookOrbit refuses it |

Other key names go into `existingSecretKeys`, `database.existingSecretKey` and `config.metadataSecretKeys`.
`bookorbit.existingSecretKeys.encryptionKey` names one more key, 64 hex digits, that BookOrbit needs only for metadata
add-ons or download clients with credentials.

In bash or zsh, this fills the Secrets without printing a value:

```sh
kubectl create namespace <namespace>    # only for a new installation
kubectl create secret generic my-bindery -n <namespace> \
  --from-file=admin_password=<(openssl rand -hex 24)
kubectl create secret generic my-bookorbit -n <namespace> \
  --from-file=jwt_secret=<(openssl rand -hex 32) \
  --from-file=setup_token=<(openssl rand -hex 32) \
  --from-file=admin_password=<(printf Aa1; openssl rand -hex 24)
kubectl create secret generic my-bookorbit-db -n <namespace> \
  --from-file=password=<(openssl rand -hex 32 | tr -d '\n')
```

Give the database role the password in the last one. To sign in as the admin yourself, pipe the password from its Secret
into your clipboard, not to the terminal.

Bindery also needs the API key that Prowlarr already uses. If your values set neither `prowlarr.apiKey` nor
`prowlarr.auth.existingSecret`, put it into a Secret with
`kubectl create secret generic my-prowlarr -n <namespace> --from-file=api_key=/dev/stdin` and set
`prowlarr.existingSecret: my-prowlarr`. Without any of the three, the chart stops and says so.

### Values for one extra volume

The claim `my-books` holds the folders above. Bindery mounts the whole volume, qBittorrent its `downloads` folder and
BookOrbit its `media` folder:

```yaml
gateway:
  restricted:
    enabled: true
    hostname: media.example.com
    proxyCIDRs: [10.244.0.0/16]       # where the gateway's proxy connects from, e.g. the pod CIDR

dataVolumes:
  books:
    existingClaim: my-books

bindery:
  enabled: true
  existingSecret: my-bindery
  dataVolume: books
  config:
    enabled: true
    mode: plan                        # for the first rollout

bookorbit:
  enabled: true
  existingSecret: my-bookorbit
  ingress:
    hostname: books.example.com
  database:
    host: postgres-rw.db.svc
    existingSecret: my-bookorbit-db
    podLabels:
      io.kubernetes.pod.namespace: db
      cnpg.io/cluster: postgres
  mediaSubPaths:
    - {mountPath: /library, volume: books, subPath: media}
  config:
    enabled: true
    mode: plan
```

One mount at `/library` lets BookOrbit move a file from a drop folder into its library; between two mounts it has to
copy. With a `ReadWriteOnce` claim, Bindery, BookOrbit and qBittorrent must run on one node (see
[Library volumes](#library-volumes-datavolumes)). To keep everything on a shared volume that is no network filesystem,
leave out `dataVolumes`, `bindery.dataVolume` and `bookorbit.mediaSubPaths`.

### First rollout

1. Look in qBittorrent for torrents that already have the category `books` or `audiobooks`, and give them another one:
   the new [limits](#seeding-and-space) apply to them too, so an old one is deleted with its files at once.
2. Install with `mode: plan`, as above. qBittorrent restarts once, and from now on it needs the new volume to start. An
   empty instance has nothing to compare, so the settings jobs only prove that they can read the Secrets and reach the
   apps:

   ```
   bookorbit 3.14.0, mode plan
   empty instance: create the admin account admin
   plan only: an empty instance has nothing to compare; apply creates everything
   ```

3. Read the logs. By default Helm does not wait for these jobs, so it does not report a failure:

   ```sh
   kubectl logs -n <namespace> -l app=bindery-config --tail=-1 --prefix
   kubectl logs -n <namespace> -l app=bookorbit-config --tail=-1 --prefix
   ```

4. Remove the two `mode` lines (`apply` is the default) and upgrade. The jobs now create the admin accounts and the
   libraries and connect Bindery to qBittorrent and Prowlarr. A good run ends with
   `check after the changes: no differences`.
5. Sign in to BookOrbit with `bookorbit.config.adminUsername` and create an account for each person; the job never does
   that. `bookorbit.config.startingPermissions` and `newUserLibraries` preset the form. The link on which the person
   sets a password is valid for 15 minutes unless you raise *Invitation link lifetime*.

Do not give people the rights to edit metadata or to upload, merge or delete books. *Write to File & Rename* and
*Move to library* rename and move files even though renaming is off, and Bindery then loses track of them. Deleting is
final: neither app has a recycle bin.

To start carefully, set `autoGrab.enabled: false` under `bindery.config.settings`: Bindery then downloads only what you
pick yourself, also for a [request](#books-requests).

With `config.enabled: false` the UI owns the settings. **Warning:** the first visitor of an empty Bindery then becomes
its administrator. With the settings job on, the route does not forward the setup call.

### Adding files by hand

Every library but `Books` has a drop folder, `<bookorbit.dockPath>/_libraries/<library>`. On the volume that is
`media/dock/_libraries/Own Books`, `Comics`, `Manga` and `BD`. The first run with `mode: apply` creates them. Copy files
in only after it, so that they get the metadata rules of their library.

- A file whose own tags match those of a metadata source (a score of 85 or more) moves into its library at once. The
  others wait on the *Library Dock* page of BookOrbit until you press *Finalize*. A comic without tags always waits, and
  a file directly in `media/dock` waits under *Unsorted*.
- Comics without tags go straight into the folder of their library (`media/comics/us`, `manga` or `bd`), one folder per
  series. BookOrbit reads the series and the number from the path and looks up the rest, so the name decides what it
  finds:

  | Library | File name | |
  |---|---|---|
  | Comics | `Saga/Saga 012.cbz` | |
  | Manga | `Berserk/Berserk v01.cbz` | MangaBaka does not understand `T01` |
  | BD | `Thorgal/Thorgal T01 - La Magicienne trahie.cbz` | for album titles of three words and more |
  | | `Largo Winch/Largo Winch - L'Héritier T01.cbz` | for shorter ones: a short title alone would find other books |

- Prefer CBZ to CBR. BookOrbit cannot write into a CBR and holds the whole file in memory while it reads it.
- Never put a file into `media/books`. Bindery does not know it, adds its own copy beside it, and can delete it together
  with the folder when you delete the title.

### Books: requests

With `bookRequests.enabled`, people ask for a book in BookOrbit and Bindery fetches it. A small helper
(`files/books/pass_requests.py`, Python standard library, in `global.pythonImage`) connects the two and looks at the
requests every minute:

1. Somebody opens *Requests*, *Request a book* in BookOrbit, picks a search result, and asks for the ebook, the
   audiobook or both.
2. The helper finds the same book in Bindery, by its Open Library id, by title and author, or by its ISBN, and hands it
   in there. Bindery adds the book, searches at once and then like for [any other book](#books-audiobooks-and-comics),
   and fetches nothing else of the author. The request is approved with the note *Looking for "Dune" by Frank Herbert.*
3. When Bindery has filed the book and BookOrbit has found it, the helper closes the request with the book, and the
   person gets a notice. That takes up to 20 minutes after the download.

If no book fits clearly, the helper turns the request down, and the notice names the closest titles. It does not leave
such a request open, because BookOrbit takes no second one for the same book while the first is.

```yaml
bookRequests:
  enabled: true
  existingSecret: my-book-requests
```

```sh
kubectl create secret generic my-book-requests -n <namespace> \
  --from-file=bindery_password=<(openssl rand -hex 24) \
  --from-file=bookorbit_password=<(printf Aa1; openssl rand -hex 24)
```

- **What it needs.** Both settings jobs in `mode: apply`: they create its two accounts, point the requests of BookOrbit
  at `bookRequests.library`, and keep BookOrbit from downloading by itself. `autoGrab.enabled` must be true in Bindery,
  or a request only puts the book on the list of wanted books.
- **Who may request.** People need the right *Request books*, which you give them on their page under *Settings*,
  *Users*. Whoever has it can start downloads. For new accounts, your list replaces the default one:
  `startingPermissions: [library_download, koreader_sync, notification_access, book_request_access]` under
  `bookorbit.config`. Without `notification_access` people read the answer only on the request itself. Nobody needs
  *Auto-approve requests* or *Download books directly*.
- **What people see.** BookOrbit goes on saying that no search sources are set up, because it knows only its own. For a
  book that is not in English, choose its language under *Request language*, or Bindery accepts English releases only;
  with `originals` (below) the helper knows the language itself. Open Library, Bindery's main source, has one title for a
  work, mostly the original one. For a translation the helper takes the record of Google Books or Hardcover, so give
  Bindery a `google_books_api_key` or a `hardcover_token`; without one such a request waits for an answer that hardly ever
  comes. For a record of Hardcover's, Bindery lists the author a second time. It cannot search for a narrator that
  somebody asks for, and the note on the request says so.
- **Original and English.** With `originals: [any]` a book that was not written in English comes twice: in its own
  language and in English, whichever of the two somebody asks for. `[fre, ger]` does so for French and German books
  only. Wikidata tells the helper in which language a book was written. For books that it does not know or calls
  English, the translations at Open Library do. The two are separate books in both apps, and the note on the request
  names the second one. The person gets a notice only for the book of the request. When Wikidata gives no answer,
  requests wait for it, but only for an hour. When Bindery's sites give none about the second one, its order follows
  within a day, and the first one does not wait. It cannot bring both when they have one title, like *Solaris*, because
  Bindery keeps one book of a title for an author: the edition in the language of the request comes then, mostly the
  English one. Nor can it when no site knows the original language, or when no indexer has the other edition. That one
  stays wanted, and every search for it counts against the daily limits of the indexers. Bindery searches twice a day by
  itself, so set `search.interval: 72h` under `bindery.config.settings`, in force after a restart of Bindery. A comic or
  a short edition of a book comes as somebody asks for it, and books added in Bindery itself come as they are.
- **Original only.** `originalOnly: [fre]` is for languages that everybody reads: a French book comes in French alone,
  also when somebody picks its English edition, which BookOrbit often shows first. It wins over `originals`, so
  `originals: [any]` with it means: the original always, and English too when it is neither English nor French. A book
  written in English comes in the edition that somebody asks for.
- **Requests of an administrator** are approved by BookOrbit itself. The helper passes them on, but cannot turn them
  down, so ask with an account of your own.
- **Requests for another library** wait for a person, and so do those that Bindery does not approve by itself: more than
  `bookRequests.perDay` a day, a book you have excluded there, or a format that is missing of a book which is there in
  another language. The log of the helper names them; approve or decline them on the *Requests* page of Bindery. If
  Bindery answers that the book is already in the library, it takes two titles for one book: close the request in
  BookOrbit with *Close this request...*, *Mark fulfilled*, or add the book by hand.
- **Cancelling** a request does not stop Bindery. Delete the book there if you do not want it any more.
- **What its accounts can do.** In Bindery it is a *requester*: it can search and make requests, nothing else. In
  BookOrbit it can answer everybody's requests and read the one library. It can neither edit nor delete books, but
  through a request it could upload files, so treat its password like that of an administrator.

The pod is ready while its last good look is less than 20 minutes old, so not before both settings jobs have run in
`mode: apply`. `kubectl logs deployment/<fullname>-book-requests -n <namespace>` shows a line for each request it passes
on, turns down or closes, and once a day a `WARNING` for one whose book is missing in one of the two apps, or for which
Bindery does not search any more. The helper recognises a book by the folder Bindery makes for it, so keep Bindery's
names for folders as they are.

To rename the account in BookOrbit, change its name in the values and delete the old account: BookOrbit cannot rename it.

To switch it off, take the right *Request books* away from people, close or cancel the open requests, set
`bookRequests.enabled: false`, and delete the two accounts, which the chart leaves alone. For the account in Bindery
choose *Keep the library* with the administrator as *New owner*: *Delete the library too* would delete its authors and
books.

### Manga

`manga.enabled: true` starts a job four times a day that follows the series you name. It searches the feed of
[Nyaa.si](https://nyaa.si) for the volumes that the library lacks, lets qBittorrent download them in the category
`manga-job` and hardlinks each one to `media/comics/manga/<Series>/<Series> v01.cbz`, where the library *Manga* of
BookOrbit finds it. It needs neither Prowlarr nor a key:

```yaml
manga:
  enabled: true
  dataVolume: books  # the volume that holds the comics; leave it out if that is sharedStorage
  series:
    - name: Berserk
    - name: "Frieren: Beyond Journey's End"
      from: 15
    - name: Detective Conan
      names: [Case Closed]
      search: Case Closed
      original: 名探偵コナン
```

- **Name.** It has to be the name in the titles of the releases, apart from capitals and punctuation. The site searches
  for the words as you write them, so accents and apostrophes count: `Journeys` does not find `Journey's`. If the titles
  carry another name, such as the Japanese, put it into `names`, and into `search` as well if they carry only that one.
  When nothing fits, the log of the job shows what the search did find.
- **What it takes.** The English digital edition: single volumes, packs (`v01-15`), packs of a finished series without
  numbers and works in one volume. A new volume mostly comes in a new pack of the whole series, and then only the
  missing files of the pack are downloaded. Chapters, scans, coloured versions, repacks, other languages and titles that
  name another edition are left out. An omnibus edition counts its volumes in another way; `edition: Omnibus Edition`
  follows that one instead. A pack without numbers can hold one without saying so.
- **In Japanese too.** With `original`, the title as the Japanese releases write it, a series gets a second set of
  volumes, `Detective Conan (Japanese)/Detective Conan (Japanese) v01.cbz`, beside the English ones and independent of
  them. `names` and `from` hold for both sets, `search` and `edition` for the English one. Single chapters, colour and
  other editions, novels, art books, spin-offs and scans of more than 400 MiB a volume are left out.
- **Japanese packs.** An archive with one volume is linked, and only its extension changes: `.zip` becomes `.cbz`. Most
  packs are one archive for all volumes, loose pictures or EPUB files, though. Out of these the job makes one `.cbz` per
  volume, with the pictures as they are, or takes out the archives of the volumes, at 15 MiB a second. Such a volume is on
  the disk twice until its torrent ends; a pack for which the disk has no room, with 5 GiB to spare, is not fetched. A
  volume with a damaged page is left out. The log says which volumes a pack lacks, and the next run takes them from
  another release.
- **Image.** For `original` the job needs `python3`, `unrar` and `7zz`. qBittorrent's default image has all three; if you
  use another one without them, set `manga.image`.
- **Part of a series is there already.** The job adds what is missing. The folder may be spelt a little differently.
- **Size.** A new series comes completely, which can be 20 GiB and more, and a Japanese set comes on top. `from` leaves
  the earlier volumes out. A run begins two new sets at most (`manga.newPerRun`), in the order of your list, and the
  others wait for the next runs. By default there are four runs a day.
- **Deleting.** A volume you delete comes back, unless you raise `from` or remove the series.
- **Trying it.** With `mode: plan` the job only writes to its log what it would fetch, for the whole list. This runs it
  at once:
  `kubectl create job -n <namespace> --from=cronjob/<release>-k8s-mediamanager-manga manga-now`
- **Trouble.** A download that has stood still for `manga.giveUpDays` days makes room for another release, if there is
  one. With `global.prometheusRule.enabled` the alert `KmmMangaStale` tells when no run has succeeded for two days.

The library and the torrents in the category tell the job what is there. Leave the torrents of that category to it.

### US comics

`comics.enabled: true` starts a job four times a day that follows the series you name on
[getcomics.org](https://getcomics.org) and files their issues into `media/comics/us/<Series> (<Year>)/`, where the library
*Comics* of BookOrbit finds them. The year is that of number 1, by which ComicVine tells the runs of one title apart:

```yaml
comics:
  enabled: true
  dataVolume: books  # the volume that holds the comics; leave it out if that is sharedStorage
  series:
    - name: Star Wars
      since: 2025
```

**Decide first whether you want this.** The site offers comics that are on sale elsewhere, and its `robots.txt` asks
programs to stay away from its download links, which the job uses. It says what it is (`comics-fetcher`), waits three
seconds before each request, ends its run when the site asks for a pause, and works around no check for browsers.

- **Name.** The title as the site writes it. An entry takes that series and all with a subtitle: `Star Wars` brings *Star
  Wars* and *Star Wars – Jedi Knights*, but not *Star Wars Insider*. Annuals have titles of their own on the site, so give
  them an entry of their own, such as `Batman 2026 Annual`.
- **What it takes.** Numbered issues that the site has posted since the year in `since`, the newest first. Packs, books,
  reprints and old comics are left out. What the site posted from April 2023 to April 2025 lies on a server for browsers
  only.
- **By hand.** Download such an issue in your browser and put it where the job would: with `mode: plan` its log names folder
  and file of everything that is missing, such as `Star Wars - Ahsoka (2024)/Star Wars - Ahsoka 007 (2025)`.
- **Time.** After `comics.minutes` a run begins no further download, and the next run goes on.
- **Deleting.** An issue you delete comes back, unless you raise `since` or remove the series first.
- **Trying it.** With `mode: plan` the job only writes to its log what it would fetch. Start it at once as
  [above](#manga), with `-comics` instead of `-manga`.
- **Trouble.** An issue of the last 30 days that cannot be fetched makes the run fail, and so do a full volume and a title
  that the site does not have. With `global.prometheusRule.enabled` the alert `KmmComicsStale` tells when no run has
  succeeded for two days. The log names the reason, and a file put by hand where the log says ends it.

### Seeding and space

- `bindery.shareLimits` ends the torrents in `books` and `audiobooks`, `manga.shareLimits` those in `manga-job`. At the first
  limit reached, by default 7 days of seeding or 7 days without activity, qBittorrent deletes the torrent **and its
  files**. The library keeps its hardlink.
  A download that was not imported by then is lost, so do not ignore the [alerts](#metrics-and-monitoring).
- A file that BookOrbit writes metadata into is a new file. The book uses its space twice until the torrent is gone,
  which is why audio files are left alone (`libraryDefaults.fileWriteAudioEnabled: false`).
- **Warning:** once a download is 7 days old (`stall.timeout_minutes`), Bindery deletes it at the first check that finds
  it standing still, even at 99 %, and blocks the release for good.
- With `bindery.shareLimits: null`, the limits of qBittorrent itself and those that Prowlarr has for an indexer apply
  instead. Limits that an earlier run has stored for an indexer stay until you change them in Bindery.
- Before you switch Bindery or the manga job off, remove the torrents of its categories with their files in qBittorrent.
  The categories lose their limits and their volume with it, so the files would stay in `downloads/` for good.

### Books: network policies

The namespace baseline lets all pods of the namespace talk to each other, and allow rules only add to it. The policies
of these pods therefore also carry deny rules:

| Pod | Accepts connections from | Connects to |
|---|---|---|
| Bindery | the gateway, its settings job, the requests helper, Prometheus in another namespace (`bindery.metrics.scraperLabels`) | qBittorrent, Prowlarr, `bindery.networkPolicy.egressFQDNs` |
| BookOrbit | the gateway, its settings job, the requests helper | the database, its add-ons, `bookorbit.networkPolicy.egressFQDNs` |
| metadata add-on | BookOrbit | `bookorbit.metadataProviders.<name>.egressFQDNs` |
| settings job | nobody | its app |
| requests helper | nobody | Bindery, BookOrbit; with `bookRequests.originals` or `originalOnly` also `www.wikidata.org` and `openlibrary.org` |
| manga job | nobody | qBittorrent, the host of `manga.url` |
| comics job | nobody | the host of `comics.url`, `comics.networkPolicy.egressFQDNs` |

`egressFQDNs` lists Cilium `toFQDNs` selectors for port 443. Your list replaces the default one, so copy the defaults
from `values.yaml` before you add a host. A missing host only stops what comes from it:

| Host | What is missing without it |
|---|---|
| `openlibrary.org` | Bindery's main source for authors and books, and one of BookOrbit's |
| `api.audnex.us`, `api.audible.com` | narrators, duration and other audiobook data |
| `covers.openlibrary.org`, `archive.org`, `*.us.archive.org`, `*.ca.archive.org`, `m.media-amazon.com`, `books.google.com`, `assets.hardcover.app`, `*.mzstatic.com`, `images.mangabaka.dev` | covers, which both apps download themselves |
| `api.hardcover.app`, `www.googleapis.com`, `comicvine.gamespot.com`, `itunes.apple.com` | that source; the first three also need a key |
| `catalogue.bnf.fr` | BnF: its covers in BookOrbit, everything in the add-on |

When you remove a host, switch its source off as well (`metadata.enrichers_disabled` in Bindery, `providers` in
BookOrbit), or lookups wait for it. That is why `dnb`, the German national library, is off: for German books, empty
`metadata.enrichers_disabled` and add `services.dnb.de` and `portal.dnb.de`.

### Books: settings as code

With `bindery.config.enabled` or `bookorbit.config.enabled`, a job writes that app's settings through its HTTP API
(`files/books/apply_config.py`, Python standard library, in `global.pythonImage`). For everything the values list, they
are the only source of truth: a change made in the UI lasts until the next run.

- **When it runs.** Each change of the settings, the script or `global.credentialsRevision` creates a new job,
  `<fullname>-<app>-config-<hash>`; it is deleted a day after it ends. A CronJob repeats the run daily
  (`config.schedule`, by default 12:10 for Bindery and 12:20 for BookOrbit in `global.timezone`; empty turns it off).
  For a run at any time:
  `kubectl create job -n <namespace> --from=cronjob/<fullname>-bindery-config bindery-config-$(date +%s)`.
- **What it logs.** One line per difference, `old -> new`, with secrets as `(secret)`. `mode: plan` stops there.
  `mode: apply` writes the differences and compares once more. A `WARNING` names what needs you, `FAILED` the step that
  did not work. The steps are independent: the others still run, and nothing is rolled back.
- **What BookOrbit's daily run adds.** It refreshes the metadata of the books added in the last
  `bookorbit.config.refreshNewBooksDays` days and writes it into their files. Then it has BookOrbit look up the books of
  one library again, the one that has waited longest and more than `refreshAllBooksDays` days. That fills gaps, adds genres
  and renews ratings, but changes no title, author, text or cover that is there, and no file: with a new file, KOReader
  would lose the exact position, bookmarks and highlights. To protect a field, for example genres you have removed, lock it
  in BookOrbit.
- **What each run of Bindery adds.** It clears finished downloads that can never be imported
  (`bindery.config.clearRefused`): fakes without a book in them, archives, and what Bindery refused as a wrong book,
  format or language. The release is blocked for that title, the torrent goes with its files, and Bindery's next search
  takes another release. Bindery itself does not try another one as long as a fake or an archive is in its queue. What
  Bindery refused because of a setting, it first judges again by the present settings: if you have allowed a format or a
  language since, the download is imported and stays. With a fake only the torrent goes and no file, because a good
  download that waits for its check in qBittorrent looks the same: that one also loses its torrent and its release, but
  its files stay in `downloads/`.
- **What it never touches.** Authors, the files of good downloads, reading data, collections and accounts, except for
  the admin account of an empty instance and the two accounts of [`bookRequests`](#books-requests). What the values do not list stays, and an unlisted library, metadata add-on,
  download client, Prowlarr connection or Bindery account is named in a `WARNING`. There are three exceptions: a listed
  library without `metadata` goes back to the general metadata rules, the sign-in of Bindery is always switched on, and
  the sync with Prowlarr drops the indexers Prowlarr no longer offers.
- **What it refuses.** A library whose folder differs from the values, because BookOrbit answers a new folder by
  deleting the library's books with their reading progress, and a changed `organizationMode`, which is fixed when a
  library is created. To go through with either, delete the library in BookOrbit and let the job create it again: the
  files stay, but reading progress, bookmarks and annotations are lost.

The ConfigMap `<fullname>-<app>-config` shows what the job works from. It holds no secret; the job reads those from
mounted files.

| Exit code | Meaning | Tried again |
|---|---|---|
| 0 | nothing to change, or everything written and checked; with `mode: plan`, the differences are listed | |
| 1 | the app did not answer within 15 minutes, it runs another version, or a step failed | up to 3 times |
| 2 | invalid values, or a Secret value that is empty or longer than one line | no |
| 3 | refused: wrong admin password, locked account, an account that is no administrator, wrong setup token, two objects with one name, a moved library folder or a changed `organizationMode` | no |
| 4 | written, but the check afterwards still finds differences | no |

A Secret or key that does not exist keeps the pod in `ContainerCreating` without a log, and `kubectl describe pod` names
it. After an hour the job gives up. Once the Secret is there, start a run with the command above.

**On an existing instance**, put the name of its admin account into `config.adminUsername` and its password into the
Secret, start with `mode: plan`, and copy into the values what the log would change but you want to keep. Objects are
matched by name: rename one in the app first and in the values second, or the job tries to create another.

**Changing a password or key.** Change it in the Secret, raise `global.credentialsRevision` and upgrade: qBittorrent and
BookOrbit restart (Cleanuparr too, with `cleanuparr.config.enabled`, and every \*arr app with an `auth` block, so do it
while no import runs), and new settings jobs run. Bindery never returns
the qBittorrent password, the Prowlarr key and its metadata keys, so the job cannot compare them. Only the job of a
change sends them again; the daily run sends one that is not stored yet, and the Prowlarr key when the connection test
fails. The two admin passwords and BookOrbit's metadata keys need no new revision: only the jobs read them, at every
run.

| Credential | What else to do |
|---|---|
| Bindery admin | first change it in Bindery (*Settings*, *General*): the job can only sign in with it |
| BookOrbit admin | first change it in BookOrbit (*Change Password*). The job tries once per run, because five wrong passwords lock the account for 15 minutes |
| database | change the password of the role at the same time |
| qBittorrent | nothing, unless Bindery gets [banned](#when-a-book-is-stuck) in between |
| Prowlarr | with `prowlarr.auth.existingSecret` nothing, Prowlarr reads the new key from the Secret; otherwise first change it in Prowlarr, and also in `prowlarr.apiKey` if that is set |
| metadata keys | nothing. Bindery keeps one that you only take out of the Secret, with a `WARNING` in the log: remove it in Bindery too |
| `jwt_secret`, `setup_token` | nothing |
| the two passwords of `bookRequests` | nothing, and no new revision: the next daily run sets them in both apps |

**Settings that need more than the job.** `search.interval`, `library.scan_interval` and `hardcover.sync_interval`
apply when Bindery restarts: the log says so, and `kubectl rollout restart deployment/<fullname>-bindery` does it. A new
`metadataPrecedence` or `regexMetadata` of a library applies to books found from then on; for the others there is
*Apply rules to existing books* in the settings of the library.

**Languages, indexer limits and libraries:**

```yaml
bindery:
  config:
    metadataProfiles:
      French:
        allowedLanguages: [fre]
    indexers:
      Some Indexer:
        dailyQueryLimit: 50
bookorbit:
  config:
    libraries:
      BD: null
```

- *A language* gets a metadata profile of its own (ISO 639-2/B codes), which you pick for an author in Bindery. With
  two languages in one profile, a release that names either beats one that names none, so a French edition can win
  over the English book. `allowedLanguages: []` allows every language.
- *An indexer* is listed under its name in Prowlarr, with `enabled`, `priority`, `dailyQueryLimit`,
  `includeParentCategories`, `freeleechOnly`, `seedRatio`, `seedTimeMinutes` or `inactiveSeedTimeMinutes`. All others
  follow `indexerDefaults` and `bindery.shareLimits`. Unlike in the \*arr apps, the higher `priority` wins; new indexers
  have 25. A search that finds nothing costs at least 4 queries per format and indexer: twice that with accents in the
  title or the author's name, three times with umlauts, and a few more with apostrophes, number words or a subtitle. An
  indexer that blocks Prowlarr is lost to the other apps too.
- *A library* set to `null` is left out; one that exists already stays in BookOrbit. A new one needs `icon`, `folders`
  and `organizationMode`. BookOrbit scans all of them every 15 minutes (`bookorbit.config.libraryDefaults`). With
  `watch: true` a file appears at once, but BookOrbit misses those that arrive while it reads others, and takes the
  discs of an audiobook for books of their own.

### Upgrading Bindery and BookOrbit

Database migrations only go forward, so a rollback needs the data from before the upgrade.

1. Stop the app (`kubectl scale deployment/<fullname>-bookorbit -n <namespace> --replicas=0`), dump BookOrbit's
   database, and snapshot the app volumes `<fullname>-bookorbit` (covers, caches and uploads) and `<fullname>-bindery`
   (its SQLite database). BookOrbit's database and volume belong together: take both while the app is stopped. Bindery
   also copies its database to `/config/backups` before it migrates it.
2. While `config.enabled` is true, Helm refuses an image that `files/books/apply_config.py` was not written for.
   Compare what the script uses between the two versions:
   - Bindery: each key in `bindery.config.settings` still exists, is writable and means the same
     (`GET /bindery/api/v1/settings/descriptors`); the fields of `/qualityprofile`, `/metadataprofile`,
     `/downloadclient`, `/prowlarr` and `/indexer`; the sign-in under `/auth`; the flags in `/system/status` that
     `SECRET_FLAGS` names; the error texts `could not reach`, `dns lookup failed`, `HTTP 403` and
     `invalid Prowlarr API key`; for `clearRefused` the routes `/queue` and `/history` and the texts in `WORTHLESS`,
     `REFUSED`, `GAVE_UP` and `HIDDEN`. `METADATA_PROFILE` holds the values of a new installation.
   - BookOrbit: `/app-settings` and the routes below it; `/metadata-preferences`, whose fields and providers are in
     `FIELDS`, `MERGE` and `NEEDS_KEY`; `/metadata-http-providers`, `/book-metadata-fetch` with the routes below it, `/libraries`,
     `/book-dock`, `/path/listing`, `/app-info` and `/books/bulk-refresh-metadata`; the sign-in under `/auth`; the
     permissions in `IMPLIED`; the error codes `LIBRARY_BUSY`, `ACCOUNT_LOCKED` and `METADATA_PROVIDER_UNREACHABLE`.
   - With `bookRequests`, also what both scripts call for it. Bindery: `/auth/users` and the routes below it, the role
     `requester`, `/auth/csrf`, `/search/book`, `/book/lookup`, `/requests` and the routes below it, the words
     `declined` and `waiting` in its refusals, and the names of its folders. BookOrbit: `/users` and the routes below
     it, `/auth/reset-password`, `/auth/refresh`, `/admin/book-request-automation`, `/admin/book-requests`, the filter
     of `/libraries/<id>/books`, `folderPath` of `/books/<id>`, and the fields of a request, `narrator` among them.
3. Adapt the script and `values.yaml`, and the fakes in `tests/books/fake_apps.py` to the new answers. Change
   `SUPPORTED_BINDERY` or `SUPPORTED_BOOKORBIT`, the `VERSION` of the fake, and the image tag with its digest together.
   Then run `python3 -B -m unittest discover -s tests/books` and `helm unittest charts/k8s-mediamanager`. The latter
   pins the name of Bindery's job, which every such change renews: copy the new name into the test.
4. Upgrade with `mode: plan`, read the log, then go back to `apply`. If Helm stops with a conflict on `.spec.replicas`,
   repeat the command with `--force-conflicts`: `kubectl scale` has taken over the number of replicas.

To roll back, stop the app, restore the dump and the snapshot of the same moment, and deploy the chart version you came
from: it holds the old image and the script for it. **Warning:** an old BookOrbit starts on a newer database without
complaint, so changing only the image looks as if it worked. An old Bindery refuses to start.

### When a book is stuck

The daily settings job clears fakes, archives and refused downloads by itself (`bindery.config.clearRefused`), so save
what you want to keep before its next run.
`KmmBinderyImportStuck` fires for what is left after 26 hours, or after 6 hours for everything when the job does not
clear. The *Queue* page of Bindery names the reason:

| Reason | What happened | What to do |
|---|---|---|
| a pack of several books, or only some tracks match | Bindery cannot split it | import the files of the book on the page *Import*, *From a folder*, or steps 1 to 3 |
| no book could be matched | the release has an unusual title | *Match to book*, or steps 1 to 3 |
| none of its files are on this host | the download stands at 100 % but Bindery cannot see it: a fault of the volume or its mounts. At 0 % it is a fake, a program that qBittorrent is told not to download, unless qBittorrent is checking the torrent or reports missing files | repair the mount, let qBittorrent check the torrent again, and press *Retry import* before the next daily run; for a fake steps 1 to 3 |
| it holds only an archive | Bindery does not unpack torrents | steps 1 to 3, or unpack it in the folder the message names and press *Retry import* |
| it is another book, or its language is not allowed | Bindery refused it and has blocked the release already | steps 2 and 3. If the file is right after all, *Match to a different book* and pick the same book: that skips both checks |
| its format is not in the quality profile | the same | steps 2 and 3, or add the format to `bindery.config.qualityProfiles`: the settings job then has Bindery judge it again |

1. Block the release for this book: on the *History* page, *Blocklist* on its *Import Failed* event
   (`POST /history/{id}/blocklist`). Otherwise the next search ends at the same release again.
2. Remove the download and its data: on the *Queue* page, *Remove* with *Also delete downloaded files from disk*
   (`DELETE /queue/{id}?deleteFiles=true`). Without that option the torrent goes, and its data stays in `downloads/`,
   where no limit ever cleans it up.
3. Search again: *Automatic search* on the book's page (`POST /book/bulk` with `{"ids": [<id>], "action": "search"}`).

The calls are below `https://<gateway.restricted.hostname>/bindery/api/v1` and take the API key from *Settings*,
*General* in the header `X-Api-Key`.

**qBittorrent refuses Bindery.** `HTTP 401` in the log of the settings job means a wrong password, although the text
beside it blames a proxy. After five such sign-ins qBittorrent bans the address of the Bindery pod for an hour and then
refuses the right password too: the log shows `HTTP 403`, and `KmmBinderyDownloadClientFailing` fires. Correct the
password (*Changing a password or key*, above), then delete the Bindery pod: the new one has a new address. The other
apps are not affected.

**BookOrbit shows books as missing.** It marks all books of a library whose folder is gone or empty, and keeps their
reading progress. When the files are back, restart BookOrbit: its first scan after a start reads every folder, while the
later ones skip folders that have not changed and leave their books marked. **Warning:** while a volume is in doubt, do
not clean the *Missing books* on the *Missing Resources* page: that deletes the books and their reading progress for
good.

## Music

Lidarr finds, names and tags albums, qBittorrent downloads them, Plex plays them. A daily job, `arr-sync`, writes the
settings of Lidarr, of Prowlarr's link to it and of the Plex music library from the Helm values, and checks the result.

Upgrading to 2.13.0:

- Lidarr exchanges data only with the apps of this chart that belong to it: qBittorrent or Transmission, Prowlarr, Plex,
  Cleanuparr and `arr-sync`. Name a dashboard or request app of yours that asks Lidarr in `lidarr.networkPolicy.ingressApps`, and
  a server that Lidarr asks in `egressApps`, both by the label `app` of their pods. A pod without this label needs one, for
  example through `podLabels` of its chart: an allow policy of your own does not help, because the deny rules win.
- The gateway reaches only the apps of this chart, each on its own port. Any other pod of this namespace behind a route (a
  dashboard, a request app, a certificate solver) needs a CiliumNetworkPolicy that admits `fromEntities: [ingress]` on its port,
  and so does a route of yours to another port of an app.
- Transmission has a policy for the gateway and its metrics. Peers and trackers stay closed, as before: open them with a policy
  of your own.
- The alerts about daily jobs have no label `cadence` any more. Set labels for your own routing in
  `global.prometheusRule.dailyAlertLabels`.
- With `gateway.restricted.proxyCIDRs`, each \*arr app that has `auth.existingSecret` redirects to `https://` and logs the
  visitor's address. Its pod restarts once.
- `arr-sync` names wishes as lost when Lidarr has read an artist in again by itself, and `restore` brings back the artists'
  options as well. It refuses a copy without wishes and says in its last line what Lidarr has.

Upgrading to 2.12.0:

- Lidarr's default image is a pinned stable release instead of a rolling build with plugins. Whoever sets
  `lidarr.image.repository` or `.tag` must now set both. Never start an older version on a newer database.
- Lidarr's network policy opens only the metadata server with its covers, the clock check and Plex's token check. Add other
  hosts, for example GitHub for plugins, with `lidarr.networkPolicy.egressFQDNs`.
- Each ServiceMonitor scrapes only its own app, and the default policy no longer opens the Kubernetes API to the pods.

### Lidarr: key and login from a Secret

| Value | Default | Meaning |
|---|---|---|
| `lidarr.auth.existingSecret` | `""` | Secret with the API key (32 hex characters), used instead of `lidarr.apiKey` |
| `lidarr.auth.existingSecretKeys.apiKey` | `api_key` | its key |
| `lidarr.appSelector` | `false` | adds `app: lidarr` to the Deployment's selector; only for a new install, a selector is immutable |

With a Secret, key, login page, port and URL base come from the environment. No ConfigMap holds the key, and nobody can log
in before a user exists: the page offers no first-run dialog, `arr-sync` or `PUT /api/v1/config/host` creates the user. The
exporter and Cleanuparr's `fromChart` read the same Secret, and so does Bindery for `prowlarr.auth`. After changing the key,
raise `global.credentialsRevision`.

The other \*arr apps accept the same `auth` block. It forces the login page there as well, so an app that runs without its
own login needs a user first (`/api/v3/config/host` in Sonarr and Radarr), and its present key belongs into the Secret.

### Volumes: copies instead of hardlinks

Lidarr writes tags into the files it imports. In a hardlinked file that would destroy the seeding torrent, so give Lidarr
separate mounts of one volume, which make hardlinks impossible. On XFS or Btrfs a copy is still instant and shares its
space with the download until the tags are written.

```yaml
dataVolumes:
  music: {existingClaim: my-music}
lidarr:
  dataVolume: music
  mediaSubPaths:
    - {mountPath: /downloads-music, volume: music, subPath: downloads}
    - {mountPath: /music, volume: music, subPath: media/music}
    - {mountPath: /recycle, volume: music, subPath: recycle/music}
plex:
  libraryVolumes: {music: music}
```

### arr-sync

`arrSync.enabled: true` adds a CronJob (default 11:30 UTC). Its settings use the field names of the app's API, so the
app's own page and its `/api/v1/...` answers show what a value means. `tests/arr_sync/contract/desired.json` shows every
kind of setting; for your own values leave `url` out, use the names of the chart's Services as hosts, and set `version` to
the version you run. Pin the images of all three apps: with a rolling tag every new version stops the job until `version`
follows. The job shares Lidarr's claim, so it runs on Lidarr's node; with `arrSync.state.existingClaim` place it with
`arrSync.nodeSelector`.

| Value | Default | Meaning |
|---|---|---|
| `arrSync.mode` | `plan` | `plan` prints the differences and runs the checks; `apply` also writes, saves the wish list and searches |
| `arrSync.suspend` | `false` | stops the schedule |
| `arrSync.search.enabled`, `.albumsPerRun` | `false`, `7` | searches wished albums without files: new releases first, then those not searched for 14 days; then lossy albums whose artist has the default profile. In runs of five or more every fifth search is for a lossy one |
| `arrSync.importRefused` | `false` | imports downloads that Lidarr refused although they are right, see below |
| `arrSync.accept` | `[]` | known deviations; they are printed but do not fail the run. `{artist: ..., reason: ...}` covers the options of an artist, `{folder: /music/..., reason: ...}` the findings of one album |
| `arrSync.state` | Lidarr's claim, `arr-sync` | folder of the wish list copies; the job mounts nothing else of the claim |
| `arrSync.apps.<app>.version` | | the version the settings were tested with; an app of any other version is not written to |

- **Declared values only.** A field that the app does not know is refused instead of ignored. Objects that are not
  declared are named and left alone, except those under `absent`. Release profiles have no name, so their list replaces
  the app's.
- **Secrets** are written as `{$file: /arr-secrets/<Secret>/<key>}`; plain text is refused. The job mounts every Secret
  named that way, sends it on every run, and never prints it.
- **Lossless, and MP3 as second choice.** A quality profile is a list of allowed qualities, best last; everything else
  ranks below. With `allowed: [{MP3: [AAC-320, MP3-320, MP3-VBR-V0]}, {Lossless: [...]}]`, the cutoff on `Lossless` and
  `upgradeAllowed: true` an album that nobody offers in lossless quality comes as MP3, and later searches look for a
  better copy. For a single exception, switch its artist to another profile, search, and switch back.

  WARNING: while songs of an album are missing, Lidarr takes any copy of it, even a worse one, and first deletes the files
  that are there. The job never searches such an album, but "Search All", a search for the artist and RSS do. Turn the
  bookmark of an incomplete album off.
- **Search sources.** `arrSync.apps.prowlarr.indexer` keeps indexers for public sites in Prowlarr; one with a login is
  added in its page. Each names its definition, which cannot be changed later. An application in Prowlarr with tags gets
  only the indexers that share one, an application without tags gets all, and it needs `syncLevel: fullSync`. Tags must
  exist in Prowlarr. Under `fields`, text goes in quotes, and a choice is its place in the sorted list, from 0. An
  indexer whose test fails is added all the same, and that run ends with a finding. Other indexers are left alone and
  not named.

  A site that Prowlarr does not know, or knows badly, gets a definition of your own in `prowlarr.definitions`: the text of
  a [Cardigann file](https://wiki.servarr.com/prowlarr/cardigann-yml-definition), which the chart puts into Prowlarr's
  folder `Definitions/Custom`. Its file name and its `name` must be ones that Prowlarr does not have. A changed text
  restarts Prowlarr.

  ```yaml
  prowlarr:
    definitions:
      my-site: |
        id: my-site
        name: My Site
        # links, caps, search ...
  arrSync:
    apps:
      prowlarr:
        indexer:
          My Site: {definitionName: my-site, enable: true, priority: 30, tags: [music]}
  ```
- **By hand:** `kubectl create job --from=cronjob/<release>-k8s-mediamanager-arr-sync arr-sync-manual`. For another
  mode change the argument: add `--dry-run=client -o json | jq '.spec.template.spec.containers[0].args = ["plan"]' |
  kubectl create -f -`.

A run fails when it finds something, so the usual alert for failed Jobs reports it; the log names each finding. When only
Prowlarr or Plex fails, Lidarr's part still runs: settings, wish list and checks. Plex's trash is emptied only in a run
without findings that had to ask Plex for no scan, because its entries hold the play counts of files that may come back,
and not while a playlist shows a file that was deleted less than a week ago, because the entry of the playlist would go
with it.
`KmmArrSyncStale` (with `global.prometheusRule.enabled`) fires when no run succeeded for two days; it needs
kube-state-metrics and a daily schedule.

| Finding | Usual cause and what to do |
|---|---|
| `quality profile ...`, `metadata profile ...`, `new albums ... instead of ...` | the artist was added with other options: correct it under Edit, or accept the artist |
| `switched off, so its n wished albums are never searched` | Monitor "None" in the Add dialog switches the artist off: turn the bookmark of the artist on |
| `last scan of ... was ...` | Plex refuses scans: look for errors of its message service (`plex.bz`) in its log. Or its periodic scan is off, as in a new installation: set `plex.preferences.ScheduledLibraryUpdatesEnabled` to `"1"` and `ScheduledLibraryUpdateInterval` to `"43200"` |
| `not in Plex`, `n of m tracks in Plex` | with `apply` Plex was asked to read the folder again and still lacks files: look for errors in its log. Or files are gone from the disk, see `files vanished` |
| `in Plex but not in Lidarr`, `files in [...]` | a folder Lidarr does not manage, or an album in two folders: rename the files in Lidarr, or remove the folder |
| `split into ...`, `one Plex album together with ...`, `under ... instead of ...` | Plex grouped differently: check the tags with Preview Retag in Lidarr, then Refresh Metadata in Plex; accept the folder of a case that stays |
| `the files differ from Lidarr's tags in ...` | the files were not tagged at import: Preview Retag for the album |
| `tagged with release ...` | the files name another edition of the album: Preview Retag. When it shows nothing, the editions differ only in their id, which Lidarr never writes alone. Nothing is broken, and the finding ends 48 hours after the import. An `accept` entry for the folder would hide every later fault of the album: remove it after those two days |
| `Lidarr has no usable cover file` | Refresh & Scan for the artist, then Preview Retag |
| `Lidarr knows no track for ...` | a leftover or an edition Lidarr does not know: Manual Import from this folder, or delete it |
| `wishes vanished: ...` | you removed them, or Lidarr dropped an artist its metadata server did not find: restore the named copy. `(now part of ...)`: MusicBrainz merged two entries, which costs the wish; restoring makes it again |
| `files vanished: ...` | files are gone from the disk without Lidarr's doing: bring them back, or let Lidarr search the album again |
| `... is added without a test ...` | the site did not answer Prowlarr, or a setting is wrong: Test in Prowlarr. The next run says nothing any more |
| `prowlarr: Indexers have no definition ...` | its text in `prowlarr.definitions` is gone or damaged; every search on it fails |
| `the metadata server does not answer ...` | wait a few days; see "Another metadata server" |
| `search stopped: ...`, `search of ...` | no indexer or download client is left, although the run has waited a quarter of an hour: System, Status in Lidarr names it |
| `download ... is in the queue since ...`, `download ... was added by hand ...`, `indexer: ...` | checked on Tuesdays: import or remove the download under Activity; repair the indexer in Prowlarr |
| `only n files of a download came in ...` | the disk was full, or a file could not be read: import the rest by hand under Activity, Queue. Or delete the files of the album; then the next run tries again |
| `refused download ...: ...` | Lidarr failed while the job looked at this download; the next run tries again. When it stays, import or remove it under Activity |
| `cannot read the wish list copy ...` | a damaged file: delete it |

**Refused downloads.** Lidarr leaves out a finished album when one title carries an addition in brackets, or when an edition
has a disc that no download holds, such as the vinyl single of a box. With `arrSync.importRefused: true` the daily run imports such
an album if all of this is true:

- Lidarr recognises the album, and its only reasons are missing songs or a song whose name is not close enough;
- the album is still wished and has no files, and the folder of its artist holds none that Lidarr could not assign;
- there are at least four files, all lossless, and each is exactly one song of one edition of the wished album;
- every length agrees within two seconds;
- no name says instrumental, a cappella, karaoke, backing track, tribute or "(clean)", unless the album's own name does;
- only whole vinyl or video discs of the edition are missing, and they are the smaller part;
- the disk keeps the free space that Lidarr's settings ask for.

The log names each import, and for every other download in Lidarr's state `importFailed` the reason why it stays out; `plan`
only writes what would happen. What stays out blocks its album until it is removed: do that with "Add to blocklist", or the next
search takes the same release again. If Cleanuparr removes failed imports, give the job two days:
`cleanuparr.config.arr.lidarr.failedImportMaxStrikes` times the interval of its queue cleaner should be at least 48 hours, or it
deletes a download before a run has seen it. When an album comes without its vinyl disc, the job turns the album's bookmark off:
Lidarr would count it as missing and load it again and again.

**Wish list.** Wishes are made in Lidarr's page. Every `apply` writes them to a dated file with MusicBrainz ids and names
only and keeps 90. To put lost wishes back, run the mode `restore` with the name of a copy as second argument
(`args = ["restore", "wishes-2027-01-31T113002Z.json"]`). Take the copy that the finding names: every later run has saved only
what was left. The restore waits until Lidarr has finished reading its files, adds the artists and albums that are missing,
switches the wishes and artists of the copy on again, with their profiles, and sets the option for new albums as in the copy. That
undoes what you have switched off since; the log names each change. Files, and editions of albums with files, stay as they are.
It follows entries
that MusicBrainz has merged. Those it no longer has are named and skipped, and the run ends as failed. An interrupted restore is
simply started again; for many artists set `.spec.activeDeadlineSeconds` of the Job to 7200 as well.

### Adding music

- **An artist:** Add New, search for the name. In the dialog set Monitor to "None" and Monitor New Albums to "No New Albums". Both
  start at "All Albums", which wishes for every studio album and which `arr-sync` reports. Keep the quality profile of the root
  folder; a choice of metadata profile appears only when there are more than two. Wait until System, Tasks shows nothing
  running for the artist: Lidarr applies "None" once more after its first scan and would switch new wishes off again. "None"
  also switches the artist off, so turn its bookmark on, then those of the albums you want. `arr-sync` names artists that have
  neither wishes nor files.
- **What happens to a wish:** with `arrSync.search.enabled` the daily job searches a few wishes a day; "Search Album" on the page of
  an album searches at once. Activity, Queue shows the download, and after the import the album appears in Plex by itself.
  Wanted, Missing lists what nobody offers yet.
- **A live album, compilation or EP** is not in the artist's list with the default metadata profile: once the artist is in the
  library, Add New, search for `lidarr:<MusicBrainz release group id>`. Added together with a new artist, the wish is lost.
  Do not save its Edit dialog before it has files: Lidarr then forgets that you added it and deletes it at the next refresh.
- **Purchases and rips:** Wanted, Manual Import, choose the folder of the album, mode "Hardlink/Copy Files". The original is not
  touched. For an album without files switch "Combine with existing files" to "Replace Existing Files": only then does Lidarr
  always tell Plex. To add tracks to an album stay on "Combine", because "Replace" moves all its files to the trash; if they do
  not appear in Plex, scan the library there.
- **Names without a format** ("Artist - Album (2024)") are never taken automatically: pick them under Interactive Search. The
  same goes for an album whose own title contains a word that a release profile blocks.
- **An album in Lidarr's trash** comes back the same way from `/recycle`.

### Songs: single songs and playlists

Lidarr knows albums only. For people who listen by playlist, `songs.enabled: true` starts a daily job that keeps
playlists in Plex and gets the songs they lack:

1. It takes over the lists: files in its inbox, and public Spotify playlists (`songs.playlists`).
2. For each song it looks for the best file in Plex's music library. Title, artist, version (live, remix, edit) and
   length must agree.
3. It loads the official recording of a missing song from YouTube Music, without an account, as it comes: Opus or AAC of
   about 130 to 150 kbit/s, never converted. It checks the file, writes tags and cover, and files it as
   `<Album artist>/<Album> (<Year>)/<number> - <Title>`.
4. It fills one playlist per list, in the order of the list, and writes into its description what is missing, unless you
   have written a text of your own there.

```yaml
songs:
  enabled: true
  plexToken: {secret: my-plex, key: token}
  library:
    existingClaim: my-singles   # Plex mounts the same folder, see plex.extraVolumeMounts
    subPath: local
    plexPath: /music-local
  playlists:
    - {name: party, title: Party, spotify: 37i9dQZF1DX0XUsuxWHRQd}
```

- **The phone is the master.** What you add, move or remove in the player stays so. The job adds what arrives, behind the
  song that stands before it in the list. A song counts as removed when it is missing in two runs, because one wrong
  answer of Plex must not cost a list. If its file is replaced on the same day and Plex's trash emptied, it can come back
  once. A playlist that you delete stays deleted until its list is sent again. If Plex shows none of several playlists,
  the run fails, because that is mostly a restored server or another account.
- **Better files.** When Lidarr brings the album, the entry moves to the better file at the same place, and the job
  deletes its own copy once no playlist shows it. Playlists that you made yourself are looked after too: if a file in
  them is replaced, the entry gets the new one. This holds for the account of `songs.plexToken`; the job cannot see the
  playlists of other accounts, and an entry there goes with the file. arr-sync, which empties Plex's trash, should use
  a token of the same account: it waits up to a week while a playlist shows a deleted file.
- **A wrong version.** Put a song of a list on a playlist named *Wrong version* (`songs.wrongVersionPlaylist`). The next
  run takes it off that playlist, throws the file away, or leaves it alone if it belongs to Lidarr, and looks for another
  recording.
- **Sure before good.** Something can speak against a file: a guest or a year that only one side names, or another album
  and a length that differs by more than a second, which is often a live recording. Such a file fills the gap, but the
  job goes on looking for a sure recording and prefers it even if it sounds less good.
- **The folder** must belong to Plex's music library and must not be one that Lidarr manages. Songs of your own may lie
  in it: the job uses them and never changes or deletes them. If arr-sync manages that library, name the folder in
  `arrSync.apps.plex.section.locations` too; the chart refuses to render without it. Then run arr-sync once with `apply`
  before the first songs run, because only it adds the folder to Plex.
- **A whole list**, for example an export with album and ISRC, goes into the inbox. Send the same name again to add songs;
  songs that are gone from the list stay, and so do the title and the order in Plex.

  ```sh
  python3 -c 'import base64, json, sys, zlib; print(base64.b64encode(zlib.compress(sys.stdin.buffer.read())).decode())' \
    < party.json    # {"name": "party", "title": "Party", "songs": [{"title": "...", "artist": "A, B", "seconds": 201.5,
                    #   "album": ..., "album_artist": ..., "date": ..., "disc": ..., "track": ..., "isrc": ...,
                    #   "explicit": true}]}, of which title, artist and seconds are needed;
                    #   with "from": "2027-01-31" beside "name" it waits in the inbox until that day
  ```

  Give that text, which holds about 1,500 songs, to a run by hand, or put the JSON as `inbox/party.json` into the folder
  `songs.stateSubPath`. While another run is at work the list waits in the inbox. A file that is no list goes to
  `inbox/refused/`, and the run fails once.

  ```sh
  kubectl create job --from=cronjob/<release>-k8s-mediamanager-songs songs-by-hand --dry-run=client -o json |
    jq --arg list "$text" '.spec.template.spec.containers[0].args = ["--list", $list]' | kubectl create -f -
  ```
- **Public Spotify playlists** show their first 100 songs only, without album. New songs stand at the end there, so follow
  a short playlist for them; its songs go to the end of the list with the same name.
- **Pace.** A run loads up to `songs.perRun` songs within `songs.minutes`, with pauses. A song without a hit, or one that
  cannot be loaded, is tried again after 1, 3, 7, 14 and then every 30 days. After four refusals in a row the run stops
  loading and fails.
- **Trouble.** YouTube changes several times a year. When songs fail with `load:`, set a newer `songs.image`; if that one
  needs other hosts, name them in `songs.networkPolicy.egressFQDNs`. With `global.prometheusRule.enabled` the alert
  `KmmSongsStale` tells when no run has succeeded for two days. `mode: plan` only writes to the log what would happen.
- **Copies.** Plex has no export of playlists, so the first run of a day saves all of them and the job's own book to
  `copies/` below `songs.stateSubPath`, for 30 days. If the book `songs.json` is lost or damaged, the job stops: put the
  latest `copies/songs-<day>.json` in its place, or it would bring back what you have removed.

The log names no songs. If the job is switched off, songs and playlists stay as they are.

### Upgrading Lidarr, Prowlarr or Plex

1. Raise the image in `tests/arr_sync/contract/lab.sh` and `version` in `desired.json` next to it, and run
   `python3 -B tests/arr_sync/contract/test_contract.py`. It needs Docker, ffmpeg and about four minutes. It removes its
   containers and volumes; the generated test tones stay in `/tmp`.
2. Make a backup in the \*arr app (System, Backup): a database never goes back to an older version.
3. Raise the image and `arrSync.apps.<app>.version` in one upgrade.

### Another metadata server

Lidarr gets all artist and album data from one server of the Servarr project. When it fails for longer, a server you run
yourself can take its place: open its image hosts with `lidarr.networkPolicy.egressFQDNs` and set
`arrSync.apps.lidarr.config.metadataprovider.metadataSource` to its address. An empty value goes back. The server must run
in the namespace of the release, with its label `app` in `lidarr.networkPolicy.egressApps`, or answer on port 443 under a host
name in `egressFQDNs`. Its cover addresses must end in
`.jpg` or `.png`: Lidarr embeds any other cover in a form that no player shows. `tests/arr_sync/contract/metadata_server.py`
rehearses the way there and back in the lab of the contract test.

## Cleanuparr

`cleanuparr.enabled: true` deploys Cleanuparr (queue cleaner, malware blocker)
at `<gateway.restricted.hostname>/cleanuparr`.

| Value | Default | Notes |
|---|---|---|
| `cleanuparr.image.tag` | `2.10.8` | a minor bump is a breaking release (may block rollback): back up `/config` first |
| `cleanuparr.service.port` | `11011` | also the app's `PORT` |
| `cleanuparr.ingress.path` | `/cleanuparr` | also the app's `BASE_PATH`; all probes use `<path>/health` (`/health/ready` fails on an unhealthy download client and would take the UI route down) |
| `cleanuparr.persistence.*` | `1Gi`, `ReadWriteOnce` | `/config`: SQLite databases, logs, keys |
| `cleanuparr.resources` | `20m`/`192Mi`, limits `500m`/`512Mi` | |
| `cleanuparr.networkPolicy.egressFQDNs` | `[]` | Cilium `toFQDNs` selectors allowed on port 443 |
| `cleanuparr.extraEnv`, `cleanuparr.nodeSelector` | empty | |

The pod runs as `global.puid` with a read-only root filesystem: the image's
entrypoint skips its chown/gosu step for non-root users, and the app writes only
to `/config` and `/tmp`. Its network policy allows no internet egress beyond
`egressFQDNs`, so the in-app version check and remote blocklists fail unless
their hosts are listed there (or the check is turned off with
`cleanuparr.config.general.statusCheckEnabled: false`).

Cleanuparr keeps its settings in SQLite databases on its config PVC. Set
`cleanuparr.config.enabled: true` to manage them from values, as described in
[Cleanuparr settings as code](#cleanuparr-settings-as-code). Otherwise the UI
owns them: keep them in a private runbook, because site-specific values do not
belong in this repository.

### Cleanuparr settings as code

With `cleanuparr.config.enabled: true`, two init containers run on every pod
start, before the app does:

1. `cleanuparr-migrate` first checks the image tag, the migrations compiled into
   the image, and the databases on the volume. It then runs the app once with an
   invalid `BASE_PATH`: the app applies the image's database migrations and stops
   before serving anything. That run logs one expected `Invalid BASE_PATH
   configuration` error. It appears in the init container log and in
   `/config/logs`, not in the in-app log viewer, and a stored log level of
   `fatal` hides it.
2. `cleanuparr-config` runs `files/cleanuparr/apply_config.py` (Python standard
   library, already in the image). It validates `cleanuparr.config` and checks
   that the database schema is exactly the one the script was written for. It
   then writes every difference and logs each change. Secrets never appear in
   the log, including credentials embedded in URLs.

Values are the only source of truth, as with the
[qBittorrent managed configuration](#qbittorrent-managed-configuration):

- A UI edit takes effect at once, but the next pod start reverts it. The
  `cleanuparr-config` log lists each reverted field. Only a new pod re-runs the
  init containers: an upgrade that changes the pod, an eviction, a node reboot,
  or `kubectl rollout restart deployment/<fullname>-cleanuparr`, which also
  enforces values on demand. A crash or liveness restart of the container
  inside the same pod does not.
- Download clients, \*arr instances, rules and notification providers that are
  missing from values get deleted. The cascades match a delete in the UI,
  including the event-history cleanup for a deleted \*arr instance.
- Items are matched by name, case-insensitively. Renaming an item in values
  therefore deletes it and creates a new one, which drops its Seeker,
  custom-format and blacklist-sync history. A UI rename keeps that history; to
  keep it, rename in the UI first and update values before the next pod start.
- Turning `general.dryRun` off purges the dry-run strikes and events, exactly
  like the UI toggle.

These are not managed:

- the account, apart from the bootstrap and `auth.apiKey` below; this covers
  its password, 2FA, OIDC and Plex link;
- runtime state: strikes, events, Seeker progress;
- the blacklist-sync schedule, which the app does not expose.

The desired state includes the \*arr API keys and download-client credentials,
so it is rendered into the Secret `<fullname>-cleanuparr-config`, for example
`kmm-k8s-mediamanager-cleanuparr-config` for release `kmm`. The scripts go into
the ConfigMap `<fullname>-cleanuparr-config-scripts`. Both are hashed into the
pod template, so a change to either restarts the pod. With `config.enabled:
false` (the default), nothing extra is rendered.

**Enabling on an existing install.** The first start prunes everything that
values do not list, so:

1. Back up `/config`.
2. Set `mode: plan`.
3. Copy settings into values until the `cleanuparr-config` log shows only the
   changes you want.
4. Switch to `mode: apply`.

| Value | Default | Notes |
|---|---|---|
| `cleanuparr.config.enabled` | `false` | |
| `cleanuparr.config.mode` | `apply` | `plan` logs the changes without writing them |
| `cleanuparr.config.externalBaseUrl` | `""` | base of the links Cleanuparr shows; empty uses `https://<gateway.restricted.hostname>` when that gateway is enabled, for components with `ingress.enabled`, and no links otherwise |
| `cleanuparr.config.resources` | `10m`/`32Mi`, limits `200m`/`128Mi` | settings container; the migrate container uses `cleanuparr.resources` |
| `cleanuparr.config.auth.*` | empty | see *Account* below |
| `cleanuparr.config.general.*` | dry run on, version check off | General page, incl. `http.*`, `log.*`, `auth.*` (trusted networks) |
| `cleanuparr.config.queueCleaner.*` | off | incl. `failedImport.*`, `stallRules`, `slowRules` |
| `cleanuparr.config.malwareBlocker.*` | off | one `{enabled, blocklistType, blocklistPath}` per \*arr type |
| `cleanuparr.config.downloadCleaner.*` | off | schedule; the rules belong to each download client |
| `cleanuparr.config.blacklistSync.*` | off | |
| `cleanuparr.config.seeker.*` | search on, proactive search off | `searchEnabled` is the switch for every search, including the replacement search after a removal: removals tell the \*arr apps not to search themselves. `proactiveSearchEnabled` adds missing-item and upgrade searches for the instances with `seeker.enabled` |
| `cleanuparr.config.arr.<type>` | no instances | `failedImportMaxStrikes` (`-1` follows the queue cleaner) and `instances` |
| `cleanuparr.config.downloadClients` | `[]` | |
| `cleanuparr.config.notifications` | `[]` | |

`values.yaml` lists every key with its default. Keys are the UI field names in
camelCase:

- An absent or `null` key takes the default.
- An unknown key, a value out of range, or a combination the app would reject
  stops the pod in `Init`. `cleanuparr-config` then writes nothing.
- Names must be unique within their list.
- Cron expressions use Quartz syntax (seconds first) and must fire every day,
  at least every 5 hours. The app's limit is 6 hours, measured in local time,
  so a 6-hour schedule fails on the night daylight saving time ends. For the
  queue and download cleaners, fires must also be at least 30 s apart.
- Sizes are written as `100MB` (KB, MB or GB).

Item fields (defaults in brackets):

| List | Fields |
|---|---|
| `arr.<type>.instances[]` | `name`; `enabled` [true]; `version` [sonarr 4, radarr 6, lidarr 3, readarr 0.4, whisparr 2 (or 3), sportarr 3, lazyLibrarian 1]; `url`; `apiKey`; `externalUrl` [""]; `fromChart` [false]: sonarr, radarr and lidarr only, derives `url`, `apiKey` and `externalUrl` from this chart; `seeker` (sonarr and radarr only): `enabled` [false], the scope of proactive search, `skipTags` [], `activeDownloadLimit` [3], `minCycleTimeDays` [7], `monitoredOnly` [true], `useCutoff`, `useCustomFormatScore`, `ignoreStruckDownloads` [false] |
| `downloadClients[]` | `name`; `enabled` [true]; `fromChart`: `qbittorrent` derives `typeName`, `host`, `urlBase`, the username from `qbittorrent.config.auth.username`, the password as a reference to the qBittorrent credential Secret (mounted into the reconciler, so the desired state holds no password) and, unless set, `externalUrl`; otherwise `typeName` (qbittorrent, deluge, transmission, utorrent, rtorrent), `host` (URL), `urlBase` [""], `username`, `password`; `externalUrl` [""]; `downloadDirectorySource` / `downloadDirectoryTarget` [""], both or neither; `seedingRules` []; `unlinked`, `deadTorrents`, `orphanedFiles` (absent = off) |
| `…seedingRules[]` | list order is the evaluation order. `name`; `categories` (at least one); `privacyType` [public] (public, private, both); `maxRatio` [-1]; `minSeedTime` [0] and `maxSeedTime` [-1], in hours; `maxRatio` or `maxSeedTime` must be 0 or more; `deleteSourceFiles` [true]; `trackerPatterns` []; `action` [delete] (delete, stop); `minSeeders` [0] (not rtorrent); `tagsAll`, `tagsAny` [] (qbittorrent, transmission); `maxInactiveDays` [-1] (qbittorrent) |
| `…unlinked` | `enabled` [false]; `targetCategory` [cleanuparr-unlinked]; `useTag` [false]; `categories` []; `ignoredRootDirs` [] |
| `…deadTorrents` | `enabled` [false]; `targetCategory` [cleanuparr-dead]; `useTag` [false]; `maxStrikes` [0], at least 3 when enabled; `categories` []; not rtorrent |
| `…orphanedFiles` | `enabled` [false]; `scanDirectories` []; `orphanedDirectory` [""]; `excludePatterns` []; `minFileAgeHours` [24]; `purgeAfterHours` [null] |
| `queueCleaner.stallRules[]` | `name`; `enabled` [true]; `maxStrikes` [3], 3 to 5000; `privacyType` [public]; `minCompletionPercentage` [0]; `maxCompletionPercentage` [100]; `resetStrikesOnProgress` [true]; `minimumProgress` [""], a size; `deletePrivateTorrentsFromClient`, `changeCategory` [false]. Enabled rules must not overlap in completion range for the same privacy type |
| `queueCleaner.slowRules[]` | the stall-rule fields without `minimumProgress`, plus `minSpeed` [""], a size per second; `maxTimeHours` [0]; `ignoreAboveSize` [""]; `ignoreWhileAltSpeedActive` [true]. Needs `minSpeed` or `maxTimeHours` |
| `notifications[]` | `name`; `type` (ntfy, notifiarr, apprise, pushover, telegram, discord, gotify); `enabled` [true]; `events`: `onFailedImportStrike`, `onStalledStrike`, `onSlowStrike`, `onQueueItemDeleted`, `onDownloadCleaned`, `onCategoryChanged`, `onSearchTriggered`, `onSearchItemGrabbed`, `onDownloadStopped`, `onForceImported` [false]; and exactly one provider block, named after the type |

Provider blocks:

- `ntfy`: `serverUrl`, `topics`, `authenticationType` [none] (none, basicauth, accesstoken), `username`, `password`, `accessToken`, `priority` [default], `tags`.
- `notifiarr`: `apiKey`, `channelId`.
- `apprise`: `mode` [api] (api, cli), `url`, `key`, `tags`, `serviceUrls`.
- `pushover`: `apiToken`, `userKey`, `devices`, `priority` [normal], `sound`, `retry`, `expire`, `tags`.
- `telegram`: `botToken`, `chatId`, `topicId`, `sendSilently`.
- `discord`: `webhookUrl`, `username`, `avatarUrl`.
- `gotify`: `serverUrl`, `applicationToken`, `priority` [5].

The network policies let the pod reach pods in its own namespace, including
this chart's \*arr apps and qBittorrent, and DNS. Any other target needs an
`egressFQDNs` entry and must serve HTTPS on port 443, for example a
notification server or an \*arr instance outside the chart.

Example:

```yaml
cleanuparr:
  enabled: true
  networkPolicy:
    egressFQDNs:
      - matchName: ntfy.example.com
  config:
    enabled: true
    queueCleaner:
      enabled: true
      cronExpression: "0 0/10 * ? * * *"
      failedImport:
        maxStrikes: 3
        patterns: ["No files found are eligible for import"]
      stallRules:
        - name: public-stalled
          maxStrikes: 18
          minimumProgress: 100MB
    arr:
      sonarr:
        instances:
          - name: sonarr
            fromChart: true
    downloadClients:
      - name: qBittorrent
        fromChart: qbittorrent
    notifications:
      - name: phone
        type: ntfy
        events: {onQueueItemDeleted: true}
        ntfy:
          serverUrl: https://ntfy.example.com
          topics: [media]
          authenticationType: accesstoken
          accessToken: "<token>"
```

**Account.**

- `auth.username` and `auth.passwordHash` create the admin account only when
  `users.db` has none, that is, on a new or wiped volume. Generate the hash with
  the password on standard input, never as an argument:
  `htpasswd -niBC 12 '' | tr -d ':\n'`.
- After that, the account is never changed, except for its API key when
  `auth.apiKey` is set.
- Without these values, a new volume opens the setup wizard.
- `auth.apiKey` (64 lowercase hex characters: `openssl rand -hex 32`) is enforced
  on every start. Leave it empty to keep the app's own key.

**Check before an upgrade.** Use `mode: plan` to see the changes in the
`cleanuparr-config` log without writing them, or validate the rendered state
offline:

```sh
( umask 077
  helm template <release> charts/k8s-mediamanager -f <values> \
    --show-only templates/cleanuparr/config.secret.yaml \
    | yq '.data."desired-state.json"' | base64 -d > /tmp/ds.json
  python3 charts/k8s-mediamanager/files/cleanuparr/apply_config.py validate --desired /tmp/ds.json
  rm /tmp/ds.json )
```

`validate` also reads the Secret files that the state names. On a workstation it therefore refuses values with
`fromChart: qbittorrent`, or with `fromChart` for an app that has an `auth` block: use `mode: plan` for those.

**Troubleshooting.** If a step fails, the pod stays in `Init`. Read the logs
with `kubectl logs <pod> -c cleanuparr-migrate` or `-c cleanuparr-config`.

`cleanuparr-migrate` exits 3 when a check refuses or the migrate-only run
fails. Its checks:

- the image tag, or a digest that belongs to another release;
- databases already migrated by a newer Cleanuparr, for example after a
  rollback;
- `BASE_PATH` or `DATABASE_PROVIDER` set in `/config/cleanuparr.json`;
- a row in `__EFMigrationsLock`, left by a migration that crashed: back up
  `/config`, then delete that row.

If the run itself failed, earlier migrations may already be applied.

`cleanuparr-config` exit codes:

| Code | Meaning |
|---|---|
| 2 | invalid values; nothing was written |
| 3 | a guard refused (schema drift, more than one account, rows with broken references); nothing was written |
| 1 | unexpected error; every database the log does not list as `committed` was rolled back |
| 4 | the changes were committed, but the re-check still finds differences |

All write locks are taken before anything is written, so a failure before the
commits leaves every database unchanged. The commits then run in the order
`events.db`, `cleanuparr.db`, `users.db`. A stop between them leaves the
earlier ones committed, and the next start plans and writes the rest.

**Upgrading Cleanuparr.** Helm refuses an image tag other than
`SUPPORTED_APP_VERSION` in `apply_config.py`. Preflight also refuses an image
whose embedded migrations do not match. To move to a new version:

1. Diff these between the two tags:
   - `code/backend/Cleanuparr.Persistence.Sqlite/Migrations/{Data,Events,Users}`;
   - `code/backend/Cleanuparr.Api/Program.cs`: the migrate-only `return` must
     still come before `RunAsync`;
   - every upstream file the script cites: the configuration models and their
     `Validate()` rules, the controllers whose delete and dry-run side effects
     it copies, `SensitiveDataHelper`, `Constants` and the UI option lists.
2. Update these in `apply_config.py`: `SUPPORTED_APP_VERSION`,
   `EXPECTED_MIGRATIONS`, `TABLE_COLUMNS`, the field definitions and the
   validators. Update `values.yaml` to match. Also update
   `IMAGE_NEWEST_MIGRATION`: the 14-digit timestamp of the newest migration id
   in the image, Postgres ones included. Get it with
   `grep -aoE '20[0-9]{12}_[A-Z][A-Za-z0-9]+' /app/Cleanuparr | sort | tail -1 | cut -d_ -f1`.
3. Run the new image once against an empty directory, for example
   `docker run --rm -v "$PWD/cfg:/config" -e BASE_PATH=/migrate.only <image>`.
   Then run `python3 tests/cleanuparr/fixtures/make_fixture.py cfg <version>
   > tests/cleanuparr/fixtures/fresh-<version>.sql`; the tests load the
   fixture named after `SUPPORTED_APP_VERSION`.
4. Run `python3 -B -m unittest discover -s tests/cleanuparr`, then test a
   throwaway pod on an empty volume.
5. Back up `/config`, then bump the image tag and the chart together.

## Metrics and monitoring

![image](.github/images/dashboard-2.png)

The chart adds an [exportarr](https://github.com/onedr0p/exportarr) sidecar to all *-arr apps. 
It also adds the dashboard config as a `configMap` in the environment. The dashboard will automatically
be added to your Graphana instance. Feel free to edit and submit Pull Requests on the dashboard.

The sidecar's probes call exportarr's `/healthz`, which answers locally; only Prometheus
scrapes of `/metrics` query the \*arr API.

`global.prometheusRule.enabled` adds the `KmmArrHealth` alert (severity warning): an
\*arr app has reported a download-client, indexer, root-folder, recycling-bin, remote-path-mapping
or import-mechanism error for 30 minutes. It reads exportarr's `*_system_health_issues`,
so enable `metrics` on every app it should cover. `KmmRestarts` names a container of the release that has restarted more
than three times within a day, for example because it is killed for its memory; it needs kube-state-metrics. With
`arrSync.enabled` there is also `KmmArrSyncStale` (see [arr-sync](#arr-sync)). For Bindery and BookOrbit these are added,
all with severity warning:

| Alert | Fires when | Needs |
|---|---|---|
| `KmmBinderyImportStuck` | finished downloads have waited 26 hours for their import, or 6 hours when no daily settings job clears the refused ones ([what to do](#when-a-book-is-stuck)) | `bindery.metrics` |
| `KmmBinderySchedulerStale` | Bindery has not looked at its downloads for more than an hour | `bindery.metrics` |
| `KmmBinderyDownloadClientFailing` | more than half of Bindery's requests to qBittorrent have failed for 30 minutes | `bindery.metrics` |
| `KmmBooksSettingsStale` | the daily run of a [settings job](#books-settings-as-code) has not succeeded for two days | kube-state-metrics |
| `KmmMangaStale` | the [manga](#manga) job has not succeeded for two days | kube-state-metrics, a run every day |
| `KmmComicsStale` | the [comics](#us-comics) job has not succeeded for two days | kube-state-metrics, a run every day |
| `KmmSongsStale` | the [songs](#songs-single-songs-and-playlists) job has not succeeded for two days | kube-state-metrics, a run every day |

Bindery needs no exporter: it serves its metrics itself, on the port of the UI at
`<bindery.ingress.path>/metrics`, without a login. The route therefore does not forward that
path, nor Bindery's own feeds for readers and Calibre (`/opds` and `/bridge`). For Prometheus, the network policy admits pods of another namespace with the labels in
`bindery.metrics.scraperLabels`. BookOrbit has no metrics.

## Gateway listeners

`gateway.restricted.sectionName` and `gateway.public.sectionName` attach the routes to
one listener of their gateway (for example the HTTPS one). Empty attaches them to every
listener whose hostname matches, cleartext HTTP included.

BookOrbit cannot be served under a path, so it has a hostname of its own on the restricted
gateway, `bookorbit.ingress.hostname`, and its own `bookorbit.ingress.sectionName`. That name
needs a listener with a certificate: BookOrbit is set up for `https://<hostname>`.

`gateway.restricted.proxyCIDRs` lists the addresses the gateway's proxy connects from, for
example the pod CIDRs. Bindery, BookOrbit and the \*arr apps that have `auth.existingSecret`
then read a visitor's address from the proxy's `X-Forwarded-For` header, for their logs and
their limits on sign-ins, and the \*arr apps redirect to `https://`. Without it, Bindery
counts all visitors as one, so five wrong passwords stop everybody's sign-ins for 15 minutes,
and BookOrbit believes that header from any private address. With a pod CIDR, every pod of the
cluster can still invent an address and get around these limits; list only the proxies
themselves if their addresses stay the same. Whatever the address, BookOrbit also locks an
account for 15 minutes after five wrong passwords. With `proxyCIDRs`, Bindery sends
`Strict-Transport-Security` for two years, which covers the whole restricted hostname and its
subdomains.

`gateway.public.responseHeaders` sets headers on every reply of the public hostname, through a
`ResponseHeaderModifier` filter on the Plex route: for example `Strict-Transport-Security` where the
hostname is not behind a CDN that adds it. Empty (the default) adds no filter.

## TODO
- [X] Finish adding support for serviceAccount
- [X] Add support for lidarr
- [X] Add metrics for Plex (Tautulli)
- [X] Add metrics for transmission
- [ ] Add support for Readarr
- [ ] Add support for sabnzbz
- [ ] Add support for Overseer
- [ ] Add support for Requestrr
- [ ] Fix transmission dashboard
- [ ] move secrets to secrets API

