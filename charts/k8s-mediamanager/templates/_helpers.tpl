{{/*
Expand the name of the chart.
*/}}
{{- define "k8s-mediamanager.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by the DNS naming spec).
If release name contains chart name it will be used as a full name.
*/}}
{{- define "k8s-mediamanager.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "k8s-mediamanager.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "k8s-mediamanager.labels" -}}
helm.sh/chart: {{ include "k8s-mediamanager.chart" .context }}
{{ include "k8s-mediamanager.selectorLabels" . }}
{{- if .context.Chart.AppVersion }}
app.kubernetes.io/version: {{ .context.Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .context.Release.Service }}
{{- end }}

{{/*
Selector labels — includes both chart-level and component-level selectors
Accepts a dict with "context" (global context) and "component" (service name)
*/}}
{{- define "k8s-mediamanager.selectorLabels" -}}
app.kubernetes.io/name: {{ include "k8s-mediamanager.name" .context }}
app.kubernetes.io/instance: {{ .context.Release.Name }}
{{- end }}

{{/*
Service selector labels — adds the `app` discriminator so services select only their own pods.
Pre-existing Deployments cannot adopt it (spec.selector is immutable); new components use it.
*/}}
{{- define "k8s-mediamanager.serviceSelectorLabels" -}}
app.kubernetes.io/name: {{ include "k8s-mediamanager.name" .context }}
app.kubernetes.io/instance: {{ .context.Release.Name }}
app: {{ .component }}
{{- end }}

{{/*
Create the name of the service account to use
*/}}
{{- define "k8s-mediamanager.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "k8s-mediamanager.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{/* Persistence claim name — returns existingClaim if set, else generated name */}}
{{/* Accepts: .context (global), .component (name), .persistence (values block) */}}
{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{- define "k8s-mediamanager.persistenceClaimName" -}}
{{- if .persistence.existingClaim -}}
{{- .persistence.existingClaim -}}
{{- else -}}
{{- include "k8s-mediamanager.fullname" .context -}}-{{ .component -}}
{{- end -}}
{{- end }}

{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{/* Data volumes: "media" is sharedStorage; each dataVolumes key is one more   */}}
{{/* library volume laid out like sharedStorage.subPaths                       */}}
{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{- define "k8s-mediamanager.sharedClaimName" -}}
{{- .Values.sharedStorage.existingClaim | default (printf "%s-shared-storage" (include "k8s-mediamanager.fullname" .)) -}}
{{- end }}

{{/* A data volume reference as a name: unset or "" is media; anything but a string fails. Accepts: .volume, .where */}}
{{- define "k8s-mediamanager.volumeRef" -}}
{{- if or (kindIs "invalid" .volume) (and (kindIs "string" .volume) (eq .volume "")) -}}
media
{{- else if kindIs "string" .volume -}}
{{- .volume -}}
{{- else -}}
{{- fail (printf "%s: %v is not a string; quote the data volume name" .where .volume) -}}
{{- end -}}
{{- end }}

{{/* Pod volume name of a data volume; fails on an unknown one. Accepts: .context, .volume, .where */}}
{{- define "k8s-mediamanager.dataVolumeName" -}}
{{- $volume := include "k8s-mediamanager.volumeRef" . -}}
{{- if eq $volume "media" -}}
media
{{- else if hasKey (.context.Values.dataVolumes | default dict) $volume -}}
media-{{ $volume }}
{{- else -}}
{{- fail (printf "%s: unknown data volume %q (media or a dataVolumes key)" .where $volume) -}}
{{- end -}}
{{- end }}

{{/* Pod volumes for the data volumes in .volumes (a list of names), media first. Accepts: .context, .volumes */}}
{{- define "k8s-mediamanager.dataVolumeSources" -}}
{{- if has "media" .volumes }}
- name: media
  persistentVolumeClaim:
    claimName: {{ include "k8s-mediamanager.sharedClaimName" .context | quote }}
{{- end }}
{{- range $name, $volume := (.context.Values.dataVolumes | default dict) }}
{{- if has $name $.volumes }}
- name: media-{{ $name }}
  persistentVolumeClaim:
    claimName: {{ $volume.existingClaim | quote }}
{{- end }}
{{- end }}
{{- end }}

{{/* The data volumes a pod's own extraVolumeMounts use, as a JSON list ("media" keeps the shared volume); a mount   */}}
{{/* naming media-<key> fails, since data volumes are mounted through the chart. Accepts: .context, .mounts,         */}}
{{/* .volumes (the pod's extra volumes), .where, .hint                                                               */}}
{{- define "k8s-mediamanager.extraMountVolumes" -}}
{{- $own := list -}}
{{- range (.volumes | default list) }}{{ $own = append $own .name }}{{ end -}}
{{- $out := list -}}
{{- range (.mounts | default list) -}}
{{- $name := toString .name -}}
{{- if and (eq $name "media") (not (has "media" $own)) -}}
{{- $out = append $out "media" -}}
{{- else if and (hasPrefix "media-" $name) (not (has $name $own)) (hasKey ($.context.Values.dataVolumes | default dict) (trimPrefix "media-" $name)) -}}
{{- fail (printf "%s.extraVolumeMounts names the data volume %s: %s" $.where $name $.hint) -}}
{{- end -}}
{{- end -}}
{{- toJson $out -}}
{{- end }}

{{/* qBittorrent mount of a data volume's downloads folder */}}
{{- define "k8s-mediamanager.downloadsMountPath" -}}
{{- if eq . "media" }}/downloads{{ else }}/downloads-{{ . }}{{ end -}}
{{- end }}

{{/* A mount's sub-path without a trailing slash; an absent or empty one mounts the whole volume ("") */}}
{{- define "k8s-mediamanager.subPath" -}}
{{- if not (kindIs "invalid" .) }}{{ trimSuffix "/" (toString .) }}{{ end -}}
{{- end }}

{{/* "true" when two mount paths are equal or one contains the other. Accepts: .a, .b */}}
{{- define "k8s-mediamanager.pathsOverlap" -}}
{{- $a := trimSuffix "/" .a -}}
{{- $b := trimSuffix "/" .b -}}
{{- if or (eq $a $b) (hasPrefix (printf "%s/" $a) $b) (hasPrefix (printf "%s/" $b) $a) }}true{{ end -}}
{{- end }}

{{/* Volumes on which an app's data mounts show .folder (a sharedStorage sub-path), as a JSON list: a whole-volume  */}}
{{/* mount shows every folder, a sub-path mount its own folder and the ones below it. Accepts: .app, .values, .folder */}}
{{- define "k8s-mediamanager.volumesShowing" -}}
{{- $folder := trimSuffix "/" .folder -}}
{{- $mounts := list -}}
{{- if .values.dataMountPath -}}
{{- $mounts = append $mounts (dict "volume" (include "k8s-mediamanager.volumeRef" (dict "volume" .values.dataVolume "where" (printf "%s.dataVolume" .app))) "subPath" "") -}}
{{- end -}}
{{- range $i, $mount := (.values.extraDataMounts | default list) -}}
{{- $mounts = append $mounts (dict "volume" (include "k8s-mediamanager.volumeRef" (dict "volume" $mount.volume "where" (printf "%s.extraDataMounts[%d].volume" $.app $i))) "subPath" "") -}}
{{- end -}}
{{- range $i, $mount := (.values.mediaSubPaths | default list) -}}
{{- $mounts = append $mounts (dict "volume" (include "k8s-mediamanager.volumeRef" (dict "volume" $mount.volume "where" (printf "%s.mediaSubPaths[%d].volume" $.app $i))) "subPath" (include "k8s-mediamanager.subPath" $mount.subPath)) -}}
{{- end -}}
{{- $own := list -}}
{{- range (.values.extraVolumes | default list) }}{{ $own = append $own .name }}{{ end -}}
{{- range (.values.extraVolumeMounts | default list) -}}
{{- if and (eq (toString .name) "media") (not (has "media" $own)) -}}
{{- $mounts = append $mounts (dict "volume" "media" "subPath" (include "k8s-mediamanager.subPath" .subPath)) -}}
{{- end -}}
{{- end -}}
{{- $out := list -}}
{{- range $mounts -}}
{{- if and (or (eq .subPath "") (eq .subPath $folder) (hasPrefix (printf "%s/" .subPath) $folder)) (not (has .volume $out)) -}}
{{- $out = append $out .volume -}}
{{- end -}}
{{- end -}}
{{- toJson $out -}}
{{- end }}

{{/* The apps that import what qBittorrent downloads, as a JSON list of {app, categories, library, server}: its       */}}
{{/* categories, its library's sharedStorage.subPaths key, and the component that serves that library.                */}}
{{- define "k8s-mediamanager.importers" -}}
{{- toJson (list
  (dict "app" "radarr" "categories" (list "radarr" "radarr-imported") "library" "movies" "server" "plex")
  (dict "app" "sonarr" "categories" (list "tv-sonarr" "tv-sonarr-imported") "library" "tv" "server" "plex")
  (dict "app" "lidarr" "categories" (list "lidarr") "library" "music" "server" "plex")
  (dict "app" "bindery" "categories" (list "books" "audiobooks") "library" "books" "server" "bookorbit")
  (dict "app" "manga" "categories" (list "manga-job") "library" "books" "server" "bookorbit")
) -}}
{{- end }}

{{/* Share limits as JSON {ratio, seedingMinutes, inactiveSeedingMinutes}, where -1 is no limit, also for a value    */}}
{{/* that is missing. Accepts: .app, .limits                                                                       */}}
{{- define "k8s-mediamanager.shareLimits" -}}
{{- $out := dict -}}
{{- /* The manga job files a download with its next run only, up to a day later; a ratio can be reached any time. */ -}}
{{- $minutes := ternary 1440 60 (eq .app "manga") -}}
{{- if and (eq .app "manga") (ge (float64 (.limits.ratio | default -1)) 0.0) -}}
{{- fail "manga.shareLimits.ratio must stay -1: qBittorrent could delete a download before the next run has filed it" -}}
{{- end -}}
{{- range $key, $least := dict "ratio" 0.1 "seedingMinutes" $minutes "inactiveSeedingMinutes" $minutes -}}
{{- $value := index $.limits $key -}}
{{- if or (kindIs "invalid" $value) (lt (float64 $value) 0.0) -}}
{{- $value = -1 -}}
{{- else if lt (float64 $value) (float64 $least) -}}
{{- fail (printf "%s.shareLimits.%s is %v: qBittorrent would delete a download before the app has imported it; use %v or more, or -1 for no limit" $.app $key $value $least) -}}
{{- end -}}
{{- /* A number, also when the values hold text: Bindery and the comparisons take nothing else. */ -}}
{{- $_ := set $out $key (float64 $value) -}}
{{- end -}}
{{- toJson $out -}}
{{- end }}

{{/* qBittorrent categories as a JSON list of {name, volume, shareLimits, stop}: an importer's categories save on  */}}
{{/* its dataVolume and end at its own share limits, if it has any, or stop when loaded (seeding: false);          */}}
{{/* plus qbittorrent.extraCategories                                                                              */}}
{{- define "k8s-mediamanager.qbittorrent.categories" -}}
{{- $v := .Values -}}
{{- $out := list -}}
{{- range $importer := (include "k8s-mediamanager.importers" . | fromJsonArray) -}}
{{- $app := index $v $importer.app -}}
{{- if ($app).enabled -}}
{{- $volume := include "k8s-mediamanager.volumeRef" (dict "volume" $app.dataVolume "where" (printf "%s.dataVolume" $importer.app)) -}}
{{- $limits := dict -}}
{{- if $app.shareLimits }}{{ $limits = include "k8s-mediamanager.shareLimits" (dict "app" $importer.app "limits" $app.shareLimits) | fromJson }}{{ end -}}
{{- /* Compared as text: --reuse-values lacks the key, and only an explicit false switches seeding off. */ -}}
{{- $stop := eq (toString $app.seeding) "false" -}}
{{- if and $stop (lt (int ((($v.qbittorrent).config).shareLimits).inactiveSeedingMinutes) 0) -}}
{{- fail (printf "%s.seeding: false needs qbittorrent.config.shareLimits.inactiveSeedingMinutes of 0 or more, or a stopped download is never removed" $importer.app) -}}
{{- end -}}
{{- range $importer.categories -}}
{{- $out = append $out (dict "name" . "volume" $volume "shareLimits" $limits "stop" $stop) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- range $i, $category := ($v.qbittorrent.extraCategories | default list) -}}
{{- if not (and (kindIs "string" $category.name) $category.name) -}}
{{- fail (printf "qbittorrent.extraCategories[%d].name is required (a string)" $i) -}}
{{- end -}}
{{- range $out -}}
{{- if eq .name $category.name -}}
{{- fail (printf "qbittorrent.extraCategories[%d]: category %s is already defined" $i $category.name) -}}
{{- end -}}
{{- end -}}
{{- $app := dict -}}
{{- if $category.app }}{{ $app = index $v $category.app | default dict }}{{ end -}}
{{- $volume := include "k8s-mediamanager.volumeRef" (dict "volume" $category.volume "where" (printf "qbittorrent.extraCategories[%d].volume" $i)) -}}
{{- $out = append $out (dict "name" $category.name "volume" $volume "stop" (eq (toString $app.seeding) "false")) -}}
{{- end -}}
{{- toJson $out -}}
{{- end }}

{{/* Data volumes qBittorrent mounts the downloads folder of, as a JSON list: media first, then each category volume */}}
{{- define "k8s-mediamanager.qbittorrent.downloadVolumes" -}}
{{- $used := list "media" -}}
{{- range (include "k8s-mediamanager.qbittorrent.categories" . | fromJsonArray) -}}
{{- $_ := include "k8s-mediamanager.dataVolumeName" (dict "context" $ "volume" .volume "where" (printf "qbittorrent category %s" .name)) -}}
{{- $used = append $used .volume -}}
{{- end -}}
{{- $out := list "media" -}}
{{- range $name, $_ := (.Values.dataVolumes | default dict) -}}
{{- if has $name $used }}{{ $out = append $out $name }}{{ end -}}
{{- end -}}
{{- toJson $out -}}
{{- end }}

{{/* Cross-component checks of the data volumes; renders nothing. Checks that could refuse 2.9.0-valid values  */}}
{{/* run only once dataVolumes is set. Accepts: the root context                                                */}}
{{- define "k8s-mediamanager.validateDataVolumes" -}}
{{- $v := .Values -}}
{{- $dataVolumes := $v.dataVolumes | default dict -}}
{{- $claims := dict (include "k8s-mediamanager.sharedClaimName" .) "media" -}}
{{- range $name, $volume := $dataVolumes -}}
{{- if or (eq $name "media") (not (regexMatch "^[a-z0-9]([-a-z0-9]{0,55}[a-z0-9])?$" $name)) -}}
{{- fail (printf "dataVolumes.%s: the name must be a lowercase DNS label of at most 57 characters, not media" $name) -}}
{{- end -}}
{{- if not (and (kindIs "map" $volume) (kindIs "string" $volume.existingClaim) $volume.existingClaim) -}}
{{- fail (printf "dataVolumes.%s.existingClaim is required (a string)" $name) -}}
{{- end -}}
{{- if hasKey $claims $volume.existingClaim -}}
{{- fail (printf "dataVolumes.%s.existingClaim %s is also the %s volume" $name $volume.existingClaim (get $claims $volume.existingClaim)) -}}
{{- end -}}
{{- $_ := set $claims $volume.existingClaim $name -}}
{{- end -}}
{{- $importers := list -}}
{{- range (include "k8s-mediamanager.importers" . | fromJsonArray) }}{{ $importers = append $importers .app }}{{ end -}}
{{- range $app := $importers -}}
{{- $values := index $v $app -}}
{{- if ($values).enabled -}}
{{- $_ := include "k8s-mediamanager.dataVolumeName" (dict "context" $ "volume" $values.dataVolume "where" (printf "%s.dataVolume" $app)) -}}
{{- range $i, $mount := ($values.extraDataMounts | default list) -}}
{{- if not (and $mount.volume $mount.mountPath) -}}
{{- fail (printf "%s.extraDataMounts[%d] needs volume and mountPath" $app $i) -}}
{{- end -}}
{{- $_ := include "k8s-mediamanager.dataVolumeName" (dict "context" $ "volume" $mount.volume "where" (printf "%s.extraDataMounts[%d].volume" $app $i)) -}}
{{- $volume := include "k8s-mediamanager.volumeRef" (dict "volume" $mount.volume "where" (printf "%s.extraDataMounts[%d].volume" $app $i)) -}}
{{- if eq $volume (include "k8s-mediamanager.volumeRef" (dict "volume" $values.dataVolume "where" (printf "%s.dataVolume" $app))) -}}
{{- fail (printf "%s.extraDataMounts[%d] mounts %s, the app's dataVolume: use dataMountPath" $app $i $volume) -}}
{{- end -}}
{{- range $j, $other := ($values.extraDataMounts | default list) -}}
{{- if and (lt $i $j) (eq $volume (include "k8s-mediamanager.volumeRef" (dict "volume" $other.volume "where" (printf "%s.extraDataMounts[%d].volume" $app $j)))) -}}
{{- fail (printf "%s.extraDataMounts[%d] and [%d] both mount %s" $app $i $j $volume) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- range $i, $category := (include "k8s-mediamanager.qbittorrent.categories" . | fromJsonArray) -}}
{{- $_ := include "k8s-mediamanager.dataVolumeName" (dict "context" $ "volume" $category.volume "where" (printf "qbittorrent category %s" $category.name)) -}}
{{- end -}}
{{- $extraCategories := list -}}
{{- range $i, $category := ($v.qbittorrent.extraCategories | default list) -}}
{{- if not (has (toString $category.app) $importers) -}}
{{- fail (printf "qbittorrent.extraCategories[%d].app must be one of %s (the app whose download client uses it)" $i (join ", " $importers)) -}}
{{- end -}}
{{- if not (index $v $category.app).enabled -}}
{{- fail (printf "qbittorrent.extraCategories[%d].app %s is not enabled" $i $category.app) -}}
{{- end -}}
{{- $extraCategories = append $extraCategories (dict "app" $category.app "volume" (include "k8s-mediamanager.volumeRef" (dict "volume" $category.volume "where" (printf "qbittorrent.extraCategories[%d].volume" $i)))) -}}
{{- end -}}
{{- if $dataVolumes -}}
{{- /* A data volume mounted through extraVolumes would bypass the checks below. */ -}}
{{- range $component := list "sonarr" "radarr" "lidarr" "prowlarr" "plex" "qbittorrent" "transmission" "tautulli" -}}
{{- if (index $v $component).enabled -}}
{{- range ((index $v $component).extraVolumes | default list) -}}
{{- if and .persistentVolumeClaim (hasKey $claims (toString .persistentVolumeClaim.claimName)) -}}
{{- fail (printf "%s.extraVolumes mounts claim %s, a data volume: mount it through the data volume values (README \"Library volumes\")" $component .persistentVolumeClaim.claimName) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $downloadsShown := dict -}}
{{- range $app := $importers -}}
{{- $values := index $v $app -}}
{{- if ($values).enabled -}}
{{- $dataVolume := include "k8s-mediamanager.volumeRef" (dict "volume" $values.dataVolume "where" (printf "%s.dataVolume" $app)) -}}
{{- $shown := include "k8s-mediamanager.volumesShowing" (dict "app" $app "values" $values "folder" $v.sharedStorage.subPaths.downloads) | fromJsonArray -}}
{{- $_ := set $downloadsShown $app $shown -}}
{{- /* The categories save on dataVolume; an app that cannot see that downloads folder never imports. */ -}}
{{- if and $v.qbittorrent.enabled (not (has $dataVolume $shown)) -}}
{{- fail (printf "%s.dataVolume is %s, but no mount of %s shows its downloads folder: set %s.dataMountPath, or a mediaSubPaths downloads entry with volume: %s" $app $dataVolume $app $app $dataVolume) -}}
{{- end -}}
{{- range $i, $mount := ($values.extraDataMounts | default list) -}}
{{- $volume := include "k8s-mediamanager.volumeRef" (dict "volume" $mount.volume "where" (printf "%s.extraDataMounts[%d].volume" $app $i)) -}}
{{- /* Only an extra category of this app serves the mount: another app's category imports by copy. */ -}}
{{- $served := false -}}
{{- range $extraCategories -}}
{{- if and (eq .app $app) (eq .volume $volume) }}{{ $served = true }}{{ end -}}
{{- end -}}
{{- if and $v.qbittorrent.enabled (not $served) -}}
{{- fail (printf "%s.extraDataMounts[%d]: no qbittorrent.extraCategories entry of %s saves on volume %s" $app $i $app $volume) -}}
{{- end -}}
{{- end -}}
{{- /* The chart connects Bindery and the manga job to qBittorrent only. */ -}}
{{- if and $v.transmission.enabled (not (has $app (list "bindery" "manga"))) (or (ne $dataVolume "media") $values.extraDataMounts) -}}
{{- fail (printf "%s imports into a volume other than media, but Transmission only downloads to media" $app) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if $v.qbittorrent.enabled -}}
{{- range $i, $category := $extraCategories -}}
{{- if not (has $category.volume (get $downloadsShown $category.app)) -}}
{{- fail (printf "qbittorrent.extraCategories[%d]: %s does not show the downloads folder of volume %s, so its downloads are never imported" $i $category.app $category.volume) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if $v.plex.enabled -}}
{{- $libraryVolumes := $v.plex.libraryVolumes | default dict -}}
{{- range $library, $_ := $libraryVolumes -}}
{{- if not (has $library (list "movies" "tv" "music")) -}}
{{- fail (printf "plex.libraryVolumes.%s: the libraries are movies, tv and music (plex.extraLibraries adds more)" $library) -}}
{{- end -}}
{{- end -}}
{{- $libraryPaths := list "/movies" "/tv" "/music" -}}
{{- range $i, $library := ($v.plex.extraLibraries | default list) -}}
{{- if not (and $library.mountPath $library.subPath $library.volume) -}}
{{- fail (printf "plex.extraLibraries[%d] needs mountPath, volume and subPath" $i) -}}
{{- end -}}
{{- range $libraryPaths -}}
{{- if include "k8s-mediamanager.pathsOverlap" (dict "a" . "b" $library.mountPath) -}}
{{- fail (printf "plex.extraLibraries[%d] mountPath %s overlaps the library mount %s" $i $library.mountPath .) -}}
{{- end -}}
{{- end -}}
{{- $_ := include "k8s-mediamanager.dataVolumeName" (dict "context" $ "volume" $library.volume "where" (printf "plex.extraLibraries[%d].volume" $i)) -}}
{{- $libraryPaths = append $libraryPaths $library.mountPath -}}
{{- end -}}
{{- /* Every volume an app imports a library into must be visible in Plex: the library mount or an extra one. */ -}}
{{- range (include "k8s-mediamanager.importers" . | fromJsonArray) -}}
{{- $library := .library -}}
{{- $app := .app -}}
{{- $values := index $v $app -}}
{{- if and ($values).enabled (eq .server "plex") -}}
{{- $folder := trimSuffix "/" (index $v.sharedStorage.subPaths $library) -}}
{{- $libraryVolume := include "k8s-mediamanager.volumeRef" (dict "volume" (get $libraryVolumes $library) "where" (printf "plex.libraryVolumes.%s" $library)) -}}
{{- range (include "k8s-mediamanager.volumesShowing" (dict "app" $app "values" $values "folder" $folder) | fromJsonArray) -}}
{{- $volume := . -}}
{{- $visible := eq $volume $libraryVolume -}}
{{- range ($v.plex.extraLibraries | default list) -}}
{{- $sub := trimSuffix "/" (toString .subPath) -}}
{{- if and (eq (include "k8s-mediamanager.volumeRef" (dict "volume" .volume "where" "plex.extraLibraries")) $volume) (or (eq $sub $folder) (hasPrefix (printf "%s/" $sub) $folder)) -}}
{{- $visible = true -}}
{{- end -}}
{{- end -}}
{{- if not $visible -}}
{{- fail (printf "%s shows %s on volume %s, which no Plex mount shows: Plex would not see the imports (plex.libraryVolumes.%s or plex.extraLibraries)" $app $folder $volume $library) -}}
{{- end -}}
{{- end -}}
{{- /* A sub-path mount below the library folder holds part of the library on its own volume. */ -}}
{{- range $i, $mount := ($values.mediaSubPaths | default list) -}}
{{- $sub := include "k8s-mediamanager.subPath" $mount.subPath -}}
{{- if hasPrefix (printf "%s/" $folder) $sub -}}
{{- $volume := include "k8s-mediamanager.volumeRef" (dict "volume" $mount.volume "where" (printf "%s.mediaSubPaths[%d].volume" $app $i)) -}}
{{- $visible := eq $volume $libraryVolume -}}
{{- range ($v.plex.extraLibraries | default list) -}}
{{- $extra := trimSuffix "/" (toString .subPath) -}}
{{- if and (eq (include "k8s-mediamanager.volumeRef" (dict "volume" .volume "where" "plex.extraLibraries")) $volume) (or (eq $extra $sub) (hasPrefix (printf "%s/" $extra) $sub)) -}}
{{- $visible = true -}}
{{- end -}}
{{- end -}}
{{- if not $visible -}}
{{- fail (printf "%s.mediaSubPaths[%d] holds %s on volume %s, which no Plex mount shows: Plex would not see the imports" $app $i $sub $volume) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if ($v.bookorbit).enabled -}}
{{- if include "k8s-mediamanager.volumesShowing" (dict "app" "bookorbit" "values" $v.bookorbit "folder" $v.sharedStorage.subPaths.downloads) | fromJsonArray -}}
{{- fail (printf "bookorbit.mediaSubPaths shows the %s folder: BookOrbit writes into the files it sees and must not reach seeding torrents" $v.sharedStorage.subPaths.downloads) -}}
{{- end -}}
{{- range $i, $mount := ($v.bookorbit.mediaSubPaths | default list) -}}
{{- if hasPrefix (printf "%s/" (trimSuffix "/" $v.sharedStorage.subPaths.downloads)) (include "k8s-mediamanager.subPath" $mount.subPath) -}}
{{- fail (printf "bookorbit.mediaSubPaths[%d] is inside the %s folder: BookOrbit writes into the files it sees and must not reach seeding torrents" $i $v.sharedStorage.subPaths.downloads) -}}
{{- end -}}
{{- end -}}
{{- if ($v.bindery).enabled -}}
{{- $folder := trimSuffix "/" $v.sharedStorage.subPaths.books -}}
{{- $volume := include "k8s-mediamanager.volumeRef" (dict "volume" $v.bindery.dataVolume "where" "bindery.dataVolume") -}}
{{- if not (has $volume (include "k8s-mediamanager.volumesShowing" (dict "app" "bookorbit" "values" $v.bookorbit "folder" $folder) | fromJsonArray)) -}}
{{- fail (printf "bindery files books in %s on volume %s, which no bookorbit.mediaSubPaths entry shows: BookOrbit would not see the imports" $folder $volume) -}}
{{- end -}}
{{- end -}}
{{- range $job := list "manga" "comics" -}}
{{- $values := index $v $job -}}
{{- if ($values).enabled -}}
{{- $where := printf "%s.dataVolume" $job -}}
{{- $volume := include "k8s-mediamanager.volumeRef" (dict "volume" $values.dataVolume "where" $where) -}}
{{- if not (has $volume (include "k8s-mediamanager.volumesShowing" (dict "app" "bookorbit" "values" $v.bookorbit "folder" $values.libraryPath) | fromJsonArray)) -}}
{{- fail (printf "%s files into %s on volume %s (%s), which no bookorbit.mediaSubPaths entry shows: BookOrbit would not see it" $job $values.libraryPath $volume $where) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if $v.qbittorrent.enabled -}}
{{- range ($v.qbittorrent.extraVolumeMounts | default list) -}}
{{- $path := trimSuffix "/" (toString .mountPath) -}}
{{- /* An exact /downloads is a duplicate mountPath; the /downloads/ shadow is refused once data volumes exist. */ -}}
{{- $collides := or (eq (toString .mountPath) "/downloads") (and $dataVolumes (eq $path "/downloads")) -}}
{{- range $name, $_ := $dataVolumes -}}
{{- if or (eq $path (printf "/downloads-%s" $name)) (hasPrefix (printf "/downloads-%s/" $name) $path) -}}
{{- $collides = true -}}
{{- end -}}
{{- end -}}
{{- if $collides -}}
{{- fail (printf "qbittorrent.extraVolumeMounts %s collides with a per-volume download mount" .mountPath) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{/* PVC — reusable PersistentVolumeClaim template                              */}}
{{/* Skipped when persistence.existingClaim is set                             */}}
{{/* Accepts: .context (global), .component (name), .persistence (values block) */}}
{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{- define "k8s-mediamanager.pvc" -}}
{{- if not .persistence.existingClaim }}
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: {{ include "k8s-mediamanager.fullname" .context }}-{{ .component }}
  labels:
    {{- include "k8s-mediamanager.labels" (dict "context" .context "component" .component) | nindent 4 }}
  {{- with .persistence.annotations }}
  annotations:
    {{- toYaml . | nindent 4 }}
  {{- end }}
spec:
  accessModes:
    {{- toYaml .persistence.accessModes | nindent 4 }}
  resources:
    requests:
      storage: {{ .persistence.size }}
  {{- if .persistence.storageClassName }}
  storageClassName: {{ .persistence.storageClassName }}
  {{- end }}
  {{- with .persistence.selector }}
  selector:
    {{- toYaml . | nindent 4 }}
  {{- end }}
{{- end }}
{{- end }}

{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{/* *arr init ConfigMap — config.xml + init script                            */}}
{{/* Accepts: .context, .component, .values (service values block)             */}}
{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{- define "k8s-mediamanager.arr.configmap" -}}
{{- if not (include "k8s-mediamanager.arr.apiKeyRef" .values) }}
apiVersion: v1
kind: ConfigMap
metadata:
  name: {{ include "k8s-mediamanager.fullname" .context }}-init-{{ .component }}
  labels:
    {{- include "k8s-mediamanager.labels" (dict "context" .context "component" .component) | nindent 4 }}
data:
  config.xml: |
    <Config>
      <UrlBase>{{ .values.ingress.path }}</UrlBase>
      <Port>{{ .values.service.port }}</Port>
      <ApiKey>{{ .values.apiKey }}</ApiKey>
      <InstanceName>{{ .values.instanceName }}</InstanceName>
      <LogLevel>{{ .values.logLevel | default "info" }}</LogLevel>
    </Config>
  init-{{ .component }}.sh: |
    #!/bin/sh
    echo "### Initializing config ###"
    if [ ! -f /{{ .component }}-config/config.xml ]; then
      cp -n /init-{{ .component }}/config.xml /{{ .component }}-config/config.xml
      echo "### No configuration found, initialized with default settings ###"
    fi
{{- end }}
{{- end }}

{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{/* The Secret key of an *arr app's API key as JSON {name, key}, or nothing while  */}}
{{/* the key sits in <component>.apiKey. Accepts the app's values.                 */}}
{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{- define "k8s-mediamanager.arr.apiKeyRef" -}}
{{- $auth := .auth | default dict -}}
{{- with $auth.existingSecret -}}
{{- toJson (dict "name" . "key" (($auth.existingSecretKeys | default dict).apiKey | default "api_key")) -}}
{{- end -}}
{{- end }}

{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{/* Settings an *arr app takes from its environment, so that no file holds its key */}}
{{/* and its login wall stands from the first start.                               */}}
{{/* Accepts: .context, .component, .values                                       */}}
{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{- define "k8s-mediamanager.arr.authEnv" -}}
{{- $prefix := upper .component -}}
- name: {{ $prefix }}__AUTH__APIKEY
  valueFrom:
    secretKeyRef:
      {{- include "k8s-mediamanager.arr.apiKeyRef" .values | fromJson | toYaml | nindent 6 }}
{{- /* WARNING: the app reads any other spelling of these two values as "no login". */}}
- name: {{ $prefix }}__AUTH__METHOD
  value: Forms
- name: {{ $prefix }}__AUTH__REQUIRED
  value: Enabled
- name: {{ $prefix }}__SERVER__URLBASE
  value: {{ .values.ingress.path | quote }}
- name: {{ $prefix }}__SERVER__PORT
  value: {{ .values.service.port | quote }}
{{- /* Without it the app redirects to http:// and logs the gateway's address for failed logins. */}}
{{- with .context.Values.gateway.restricted.proxyCIDRs }}
- name: {{ $prefix }}__SERVER__TRUSTEDNETWORKS
  value: {{ join "," . | quote }}
{{- end }}
- name: {{ $prefix }}__APP__INSTANCENAME
  value: {{ .values.instanceName | quote }}
- name: {{ $prefix }}__LOG__LEVEL
  value: {{ .values.logLevel | default "info" | quote }}
- name: {{ $prefix }}__LOG__ANALYTICSENABLED
  value: "false"
{{- end }}

{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{/* Pod security context — shared by all services                             */}}
{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{- define "k8s-mediamanager.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ .Values.global.puid }}
runAsGroup: {{ .Values.global.pgid }}
fsGroup: {{ .Values.global.pgid }}
{{- /* WARNING: without OnRootMismatch, the kubelet changes the group of every file of a volume at each pod start when
its CSI driver has the fsGroupPolicy File. */}}
fsGroupChangePolicy: OnRootMismatch
seccompProfile:
  type: RuntimeDefault
{{- end }}

{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{/* Container security context — hardened, shared by all containers           */}}
{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{- define "k8s-mediamanager.containerSecurityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop:
    - ALL
{{- end }}

{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{/* ConfigMap with Prowlarr's own indexer definitions, or nothing. Its name      */}}
{{/* follows the content, so that a change restarts Prowlarr, which reads them    */}}
{{/* only at its start.                                                           */}}
{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{- define "k8s-mediamanager.prowlarr.definitionsName" -}}
{{- $definitions := .Values.prowlarr.definitions | default dict -}}
{{- if and .Values.prowlarr.enabled $definitions -}}
{{- range $name, $text := $definitions -}}
{{- if not (regexMatch "^[a-z0-9]([a-z0-9-]*[a-z0-9])?$" $name) -}}
{{- fail (printf "prowlarr.definitions: %q must be lower case letters, digits and dashes" $name) -}}
{{- end -}}
{{- if not (kindIs "string" $text) -}}
{{- fail (printf "prowlarr.definitions.%s must be text (|), because the order of its fields counts" $name) -}}
{{- end -}}
{{- /* One broken definition can cost Prowlarr its whole list of sites. */ -}}
{{- $parsed := fromYaml $text -}}
{{- range list "id" "name" "links" "caps" "search" -}}
{{- if empty (get $parsed .) -}}
{{- fail (printf "prowlarr.definitions.%s has no %s, or is no valid YAML: %v" $name . ($parsed.Error | default "")) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- printf "%s-prowlarr-definitions-%s" (include "k8s-mediamanager.fullname" .) (toJson $definitions | sha256sum | trunc 8) -}}
{{- end -}}
{{- end }}

{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{/* Init container — copies config.xml if missing                             */}}
{{/* Accepts: .context, .component                                             */}}
{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{- define "k8s-mediamanager.arr.initContainer" -}}
- name: config-{{ .component }}
  image: "{{ .context.Values.global.initImage.repository }}:{{ .context.Values.global.initImage.tag }}"
  imagePullPolicy: {{ .context.Values.global.initImage.pullPolicy }}
  command: ["/init-{{ .component }}/init-{{ .component }}.sh"]
  volumeMounts:
    - name: init-files
      mountPath: /init-{{ .component }}
    - name: config
      mountPath: /{{ .component }}-config
  securityContext:
    {{- include "k8s-mediamanager.containerSecurityContext" . | nindent 4 }}
  resources:
    requests:
      cpu: "10m"
      memory: "16Mi"
    limits:
      cpu: "100m"
      memory: "64Mi"
{{- end }}

{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{/* Common environment variables for all services                             */}}
{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{- define "k8s-mediamanager.commonEnv" -}}
- name: PUID
  value: "{{ .Values.global.puid }}"
- name: PGID
  value: "{{ .Values.global.pgid }}"
- name: TZ
  value: "{{ .Values.global.timezone }}"
{{- end }}

{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{/* Exportarr metrics sidecar container                                       */}}
{{/* Accepts: .context, .component, .values (service values), .metricsArg      */}}
{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{- define "k8s-mediamanager.metrics.exportarr" -}}
- name: metrics
  securityContext:
    {{- include "k8s-mediamanager.containerSecurityContext" . | nindent 4 }}
  image: "{{ .values.metrics.image.repository }}:{{ .values.metrics.image.tag }}"
  imagePullPolicy: {{ .values.metrics.image.pullPolicy }}
  args:
    - {{ .component }}
  env:
    - name: PORT
      value: {{ .values.metrics.port | quote }}
    - name: URL
      value: "http://localhost:{{ .values.service.port }}{{ .values.ingress.path }}"
    - name: APIKEY
      {{- with include "k8s-mediamanager.arr.apiKeyRef" .values }}
      valueFrom:
        secretKeyRef:
          {{- fromJson . | toYaml | nindent 10 }}
      {{- else }}
      value: {{ .values.apiKey }}
      {{- end }}
    {{- with .extraEnv }}
    {{- toYaml . | nindent 4 }}
    {{- end }}
  ports:
    - name: metrics
      containerPort: {{ .values.metrics.port }}
  {{- /* /healthz answers locally; /metrics would fan out to the *arr API on every probe. */}}
  livenessProbe:
    httpGet:
      path: /healthz
      port: metrics
    initialDelaySeconds: 15
    periodSeconds: 30
    timeoutSeconds: 10
  readinessProbe:
    httpGet:
      path: /healthz
      port: metrics
    initialDelaySeconds: 15
    periodSeconds: 30
    timeoutSeconds: 10
  # Bounded default so the sidecar passes admission policies that require resources on every
  # container. Override per app via <component>.metrics.resources.
  resources:
    {{- toYaml (.values.metrics.resources | default (dict "requests" (dict "cpu" "10m" "memory" "32Mi") "limits" (dict "cpu" "100m" "memory" "64Mi"))) | nindent 4 }}
{{- end }}

{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{/* Service — reusable Service template                                       */}}
{{/* Accepts: .context, .component, .values (service values)                   */}}
{{/* Optional: .extraPorts (list of additional port dicts)                      */}}
{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{- define "k8s-mediamanager.service" -}}
apiVersion: v1
kind: Service
metadata:
  name: {{ include "k8s-mediamanager.fullname" .context }}-{{ .component }}
  labels:
    {{- include "k8s-mediamanager.labels" (dict "context" .context "component" .component) | nindent 4 }}
    app: {{ .component }}
spec:
  {{- if .ipFamilyPolicy }}
  ipFamilyPolicy: {{ .ipFamilyPolicy }}
  {{- else }}
  ipFamilyPolicy: {{ .context.Values.global.ipFamilyPolicy }}
  {{- end }}
  {{- if .ipFamilies }}
  ipFamilies:
    {{- toYaml .ipFamilies | nindent 4 }}
  {{- else if .context.Values.global.ipFamilies }}
  ipFamilies:
    {{- toYaml .context.Values.global.ipFamilies | nindent 4 }}
  {{- end }}
  type: {{ .serviceType | default "ClusterIP" }}
  ports:
    - name: {{ .component }}-port
      port: {{ .port }}
      targetPort: {{ .targetPort | default .port }}
      protocol: TCP
      {{- if .nodePort }}
      nodePort: {{ .nodePort }}
      {{- end }}
    {{- range .extraPorts }}
    - name: {{ .name }}
      port: {{ .port }}
      targetPort: {{ .targetPort | default .port }}
      protocol: {{ .protocol | default "TCP" }}
      {{- if .nodePort }}
      nodePort: {{ .nodePort }}
      {{- end }}
    {{- end }}
  selector:
    {{- include "k8s-mediamanager.serviceSelectorLabels" (dict "context" .context "component" .component) | nindent 4 }}
{{- end }}

{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{/* HTTPRoute — reusable Gateway API HTTPRoute                                */}}
{{/* Accepts: .context, .component, .gatewayName, .gatewayNamespace,           */}}
{{/*          .hostname, .path, .port                                          */}}
{{/* Optional: .sectionName, .responseHeaders (name: value map, set on replies) */}}
{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{- define "k8s-mediamanager.httproute" -}}
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata:
  name: {{ include "k8s-mediamanager.fullname" .context }}-{{ .component }}
  labels:
    {{- include "k8s-mediamanager.labels" (dict "context" .context "component" .component) | nindent 4 }}
spec:
  parentRefs:
    - name: {{ .gatewayName }}
      namespace: {{ .gatewayNamespace }}
      {{- with .sectionName }}
      sectionName: {{ . }}
      {{- end }}
  hostnames:
    - {{ .hostname | quote }}
  rules:
    - matches:
        - path:
            type: PathPrefix
            value: {{ .path }}
      backendRefs:
        - name: {{ include "k8s-mediamanager.fullname" .context }}-{{ .component }}
          port: {{ .port }}
      {{- with .responseHeaders }}
      filters:
        - type: ResponseHeaderModifier
          responseHeaderModifier:
            set:
              {{- range $name, $value := . }}
              - name: {{ $name | quote }}
                value: {{ $value | quote }}
              {{- end }}
      {{- end }}
{{- end }}

{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{/* ServiceMonitor — reusable Prometheus ServiceMonitor                       */}}
{{/* Accepts: .context, .component                                             */}}
{{/* Optional: .extraEndpoints (list of additional endpoint dicts)             */}}
{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{- define "k8s-mediamanager.servicemonitor" -}}
apiVersion: monitoring.coreos.com/v1
kind: ServiceMonitor
metadata:
  name: {{ include "k8s-mediamanager.fullname" .context }}-{{ .component }}
  labels:
    {{- include "k8s-mediamanager.labels" (dict "context" .context "component" .component) | nindent 4 }}
spec:
  selector:
    matchLabels:
      {{- include "k8s-mediamanager.serviceSelectorLabels" (dict "context" .context "component" .component) | nindent 6 }}
  endpoints:
    - port: metrics
      scheme: http
      path: /metrics
    {{- range .extraEndpoints }}
    - port: {{ .port }}
      scheme: {{ .scheme | default "http" }}
      path: {{ .path | default "/metrics" }}
    {{- end }}
{{- end }}

{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{/* *arr Deployment — full deployment for radarr/sonarr/lidarr/prowlarr       */}}
{{/* Accepts: .context, .component, .values (service values)                   */}}
{{/* Optional: .extraContainers, .extraVolumes, .extraInitContainers           */}}
{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{- define "k8s-mediamanager.arr.deployment" -}}
{{- $keyRef := include "k8s-mediamanager.arr.apiKeyRef" .values }}
apiVersion: apps/v1
kind: Deployment
metadata:
  name: {{ include "k8s-mediamanager.fullname" .context }}-{{ .component }}
  labels:
    {{- include "k8s-mediamanager.labels" (dict "context" .context "component" .component) | nindent 4 }}
spec:
  revisionHistoryLimit: {{ .context.Values.global.revisionHistoryLimit }}
  strategy:
    type: Recreate
  replicas: 1
  selector:
    matchLabels:
      {{- include "k8s-mediamanager.selectorLabels" (dict "context" .context "component" .component) | nindent 6 }}
      {{- if .values.appSelector }}
      app: {{ .component }}
      {{- end }}
  template:
    metadata:
      {{- if $keyRef }}
      annotations:
        credentials/revision: {{ .context.Values.global.credentialsRevision | quote }}
      {{- end }}
      labels:
        {{- include "k8s-mediamanager.selectorLabels" (dict "context" .context "component" .component) | nindent 8 }}
        app: {{ .component }}
    spec:
      {{- /* Outlasts the .NET host shutdown timeout (up to 30 s) so the app exits on its own. In-flight
      imports are still abandoned (non-atomic copies leave a truncated file): roll with an idle queue. */}}
      {{- $grace := .values.terminationGracePeriodSeconds }}
      terminationGracePeriodSeconds: {{ kindIs "invalid" $grace | ternary 120 $grace | int }}
      {{- if .context.Values.serviceAccount.create }}
      serviceAccountName: {{ include "k8s-mediamanager.serviceAccountName" .context }}
      {{- end }}
      securityContext:
        {{- include "k8s-mediamanager.podSecurityContext" .context | nindent 8 }}
      {{- if or (not $keyRef) .extraInitContainers }}
      initContainers:
        {{- if not $keyRef }}
        {{- include "k8s-mediamanager.arr.initContainer" (dict "context" .context "component" .component) | nindent 8 }}
        {{- end }}
        {{- with .extraInitContainers }}
        {{- toYaml . | nindent 8 }}
        {{- end }}
      {{- end }}
      containers:
        - name: {{ .component }}
          securityContext:
            runAsUser: {{ .context.Values.global.puid }}
            runAsGroup: {{ .context.Values.global.pgid }}
            {{- include "k8s-mediamanager.containerSecurityContext" . | nindent 12 }}
          env:
            {{- include "k8s-mediamanager.commonEnv" .context | nindent 12 }}
            {{- if $keyRef }}
            {{- include "k8s-mediamanager.arr.authEnv" (dict "context" .context "component" .component "values" .values) | nindent 12 }}
            {{- end }}
            {{- with .values.extraEnv }}
            {{- toYaml . | nindent 12 }}
            {{- end }}
          image: "{{ .values.image.repository }}:{{ .values.image.tag }}"
          imagePullPolicy: {{ .values.image.pullPolicy }}
          {{- /* 5 min for database migrations after an image bump; liveness would kill them. */}}
          startupProbe:
            httpGet:
              path: {{ .values.ingress.path }}
              port: {{ .values.service.port }}
            periodSeconds: 10
            timeoutSeconds: 10
            failureThreshold: 30
          livenessProbe:
            httpGet:
              path: {{ .values.ingress.path }}
              port: {{ .values.service.port }}
            initialDelaySeconds: 15
            timeoutSeconds: 10
          readinessProbe:
            httpGet:
              path: {{ .values.ingress.path }}
              port: {{ .values.service.port }}
            initialDelaySeconds: 15
            timeoutSeconds: 10
          ports:
            - name: {{ .component }}-port
              containerPort: {{ .values.service.port }}
              protocol: TCP
          volumeMounts:
            - name: config
              mountPath: /config
            - name: tmp
              mountPath: /tmp
            {{- include "k8s-mediamanager.validateDataVolumes" .context }}
            {{- $dataMounts := list }}
            {{- with .values.dataMountPath }}
            {{- $dataMounts = append $dataMounts (dict "mountPath" . "path" (trimSuffix "/" .) "volume" (include "k8s-mediamanager.volumeRef" (dict "volume" $.values.dataVolume "where" (printf "%s.dataVolume" $.component))) "label" (printf "%s.dataMountPath" $.component)) }}
            {{- end }}
            {{- range $i, $mount := (.values.extraDataMounts | default list) }}
            {{- $dataMounts = append $dataMounts (dict "mountPath" $mount.mountPath "path" (trimSuffix "/" $mount.mountPath) "volume" (include "k8s-mediamanager.volumeRef" (dict "volume" $mount.volume "where" (printf "%s.extraDataMounts[%d].volume" $.component $i))) "label" (printf "%s.extraDataMounts[%d]" $.component $i)) }}
            {{- end }}
            {{- /* A mount at or inside a data mount splits it again, so link() fails with EXDEV. */}}
            {{- range $i, $data := $dataMounts }}
            {{- range $.values.mediaSubPaths }}
            {{- if include "k8s-mediamanager.pathsOverlap" (dict "a" $data.path "b" .mountPath) }}
            {{- fail (printf "%s %s overlaps mediaSubPaths mountPath %s" $data.label $data.path .mountPath) }}
            {{- end }}
            {{- end }}
            {{- range $j, $other := $dataMounts }}
            {{- if and (lt $i $j) (include "k8s-mediamanager.pathsOverlap" (dict "a" $data.path "b" $other.path)) }}
            {{- fail (printf "%s %s overlaps %s %s" $data.label $data.path $other.label $other.path) }}
            {{- end }}
            {{- end }}
            {{- end }}
            {{- $usedVolumes := list }}
            {{- range $i, $mount := .values.mediaSubPaths }}
            {{- $volume := include "k8s-mediamanager.volumeRef" (dict "volume" $mount.volume "where" (printf "%s.mediaSubPaths[%d].volume" $.component $i)) }}
            - name: {{ include "k8s-mediamanager.dataVolumeName" (dict "context" $.context "volume" $volume "where" (printf "%s.mediaSubPaths[%d]" $.component $i)) }}
              mountPath: {{ $mount.mountPath | quote }}
              subPath: {{ $mount.subPath | quote }}
            {{- $usedVolumes = append $usedVolumes $volume }}
            {{- end }}
            {{- range $dataMounts }}
            - name: {{ include "k8s-mediamanager.dataVolumeName" (dict "context" $.context "volume" .volume "where" .label) }}
              mountPath: {{ .mountPath | quote }}
            {{- $usedVolumes = append $usedVolumes .volume }}
            {{- end }}
            {{- $ownVolumes := concat (.extraVolumes | default list) (.values.extraVolumes | default list) }}
            {{- $usedVolumes = concat $usedVolumes (include "k8s-mediamanager.extraMountVolumes" (dict "context" .context "mounts" .values.extraVolumeMounts "volumes" $ownVolumes "where" .component "hint" "mount it with mediaSubPaths[].volume or extraDataMounts") | fromJsonArray) }}
            {{- with .values.extraVolumeMounts }}
            {{- toYaml . | nindent 12 }}
            {{- end }}
          {{- with .values.resources }}
          resources:
            {{- toYaml . | nindent 12 }}
          {{- end }}
        {{- if .values.metrics.enabled }}
        {{- include "k8s-mediamanager.metrics.exportarr" (dict "context" .context "component" .component "values" .values "extraEnv" .metricsExtraEnv) | nindent 8 }}
        {{- end }}
        {{- with .extraContainers }}
        {{- toYaml . | nindent 8 }}
        {{- end }}
      volumes:
        {{- with include "k8s-mediamanager.dataVolumeSources" (dict "context" .context "volumes" $usedVolumes) | trim }}
        {{- . | nindent 8 }}
        {{- end }}
        - name: config
          persistentVolumeClaim:
            claimName: {{ include "k8s-mediamanager.persistenceClaimName" (dict "context" .context "component" .component "persistence" .values.persistence) }}
        {{- if not $keyRef }}
        - name: init-files
          configMap:
            defaultMode: 493
            name: {{ include "k8s-mediamanager.fullname" .context }}-init-{{ .component }}
        {{- end }}
        - name: tmp
          emptyDir: {}
        {{- with .extraVolumes }}
        {{- toYaml . | nindent 8 }}
        {{- end }}
        {{- with .values.extraVolumes }}
        {{- toYaml . | nindent 8 }}
        {{- end }}
      {{- with .values.nodeSelector }}
      nodeSelector:
        {{- toYaml . | nindent 8 }}
      {{- end }}
{{- end }}

{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{/* qBittorrent WebUI credential Secret: existingSecret, else the one the chart */}}
{{/* renders from qbittorrent.config.auth.password                             */}}
{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{- define "k8s-mediamanager.qbittorrent.authSecretName" -}}
{{- .Values.qbittorrent.config.auth.existingSecret | default (printf "%s-qbittorrent-auth" (include "k8s-mediamanager.fullname" .)) -}}
{{- end }}

{{- define "k8s-mediamanager.qbittorrent.authPasswordKey" -}}
{{- if .Values.qbittorrent.config.auth.existingSecret -}}
{{- (.Values.qbittorrent.config.auth.existingSecretKeys | default dict).password | default "webui_password" -}}
{{- else -}}
webui_password
{{- end -}}
{{- end }}

{{/* WebUI API key in the existing Secret, or "" (the chart-rendered Secret carries no API key) */}}
{{- define "k8s-mediamanager.qbittorrent.authApiKeyKey" -}}
{{- if .Values.qbittorrent.config.auth.existingSecret -}}
{{- (.Values.qbittorrent.config.auth.existingSecretKeys | default dict).apiKey | default "api_key" -}}
{{- end -}}
{{- end }}

{{- /* The Secrets with *arr keys that the desired state refers to, as JSON {Secret name: volume name}. */ -}}
{{- define "k8s-mediamanager.cleanuparr.arrSecrets" -}}
{{- $out := dict -}}
{{- if include "k8s-mediamanager.cleanuparr.configEnabled" . -}}
{{- $values := .Values -}}
{{- $mounted := ternary (include "k8s-mediamanager.qbittorrent.authSecretName" .) "" (not (empty (include "k8s-mediamanager.cleanuparr.usesQbittorrent" .))) -}}
{{- range $type, $spec := ((.Values.cleanuparr.config | default dict).arr | default dict) -}}
{{- range $spec.instances -}}
{{- if .fromChart -}}
{{- with include "k8s-mediamanager.arr.apiKeyRef" (index $values $type | default dict) -}}
{{- $name := (fromJson .).name -}}
{{- if not (or (eq $name $mounted) (hasKey $out $name)) }}{{ $_ := set $out $name (printf "%s-key" $type) }}{{ end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- toJson $out -}}
{{- end }}

{{/* "true" when a Cleanuparr download client takes its credentials from this chart's qBittorrent */}}
{{- define "k8s-mediamanager.cleanuparr.usesQbittorrent" -}}
{{- if include "k8s-mediamanager.cleanuparr.configEnabled" . -}}
{{- range ((.Values.cleanuparr.config | default dict).downloadClients | default list) -}}
{{- if eq (toString .fromChart) "qbittorrent" }}true{{ end -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{/* Cleanuparr settings as code: the app version the reconciler was written    */}}
{{/* for, read from the script so the two can never drift apart                */}}
{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{- define "k8s-mediamanager.cleanuparr.supportedVersion" -}}
{{- $line := regexFind "SUPPORTED_APP_VERSION = \"[0-9]+\\.[0-9]+\\.[0-9]+\"" (.Files.Get "files/cleanuparr/apply_config.py") -}}
{{- if not $line }}{{ fail "files/cleanuparr/apply_config.py is missing from the chart package" }}{{ end -}}
{{- $line | trimPrefix "SUPPORTED_APP_VERSION = \"" | trimSuffix "\"" -}}
{{- end }}

{{/* "true" when Cleanuparr settings as code is on; tolerates cleanuparr.config: null */}}
{{- define "k8s-mediamanager.cleanuparr.configEnabled" -}}
{{- if and .Values.cleanuparr.enabled (.Values.cleanuparr.config | default dict).enabled }}true{{ end -}}
{{- end }}

{{/* Cleanuparr link to a chart component under .base (externalBaseUrl or the gateway), or "" */}}
{{/* Accepts: .base (https://host, may be ""), .values (component values block) */}}
{{- define "k8s-mediamanager.cleanuparr.externalUrl" -}}
{{- if and .base .values.ingress.enabled -}}
{{- printf "%s%s" .base (trimSuffix "/" .values.ingress.path) -}}
{{- end -}}
{{- end }}

{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{/* Cleanuparr desired state (compact JSON) from cleanuparr.config; fromChart  */}}
{{/* items take URLs and credentials from this chart's components               */}}
{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{- define "k8s-mediamanager.cleanuparr.desiredState" -}}
{{- $v := .Values -}}
{{- $cfg := $v.cleanuparr.config | default dict -}}
{{- $supported := include "k8s-mediamanager.cleanuparr.supportedVersion" . -}}
{{- $tag := toString $v.cleanuparr.image.tag -}}
{{- $tagVer := "" -}}
{{- if regexMatch "^v?[0-9]+\\.[0-9]+\\.[0-9]+(@sha256:[0-9a-f]{64})?$" $tag -}}
{{- $tagVer = regexFind "[0-9]+\\.[0-9]+\\.[0-9]+" $tag -}}
{{- end -}}
{{- if ne $tagVer $supported -}}
{{- fail (printf "cleanuparr.config supports Cleanuparr %s only, image tag is %s: follow README 'Upgrading Cleanuparr' and update files/cleanuparr/apply_config.py before bumping." $supported $tag) -}}
{{- end -}}
{{- $mode := $cfg.mode | default "apply" -}}
{{- if not (has (toString $mode) (list "apply" "plan")) -}}
{{- fail (printf "cleanuparr.config.mode must be apply or plan, got %v" $mode) -}}
{{- end -}}
{{- /* ASP.NET also maps DOTNET_ and ASPNETCORE_ prefixed variables onto the same setting. */ -}}
{{- range $v.cleanuparr.extraEnv -}}
{{- $value := lower (trim (toString (.value | default ""))) -}}
{{- if and (regexMatch "(?i)^((DOTNET|ASPNETCORE)_)?DATABASE_PROVIDER$" (toString .name)) (or .valueFrom (not (has $value (list "" "sqlite")))) -}}
{{- fail "cleanuparr.config writes the SQLite databases; remove DATABASE_PROVIDER from cleanuparr.extraEnv" -}}
{{- end -}}
{{- end -}}
{{- $base := "" -}}
{{- if $cfg.externalBaseUrl -}}
{{- $base = trimSuffix "/" (toString $cfg.externalBaseUrl) -}}
{{- else if $v.gateway.restricted.enabled -}}
{{- $base = printf "https://%s" $v.gateway.restricted.hostname -}}
{{- end -}}
{{- $fullname := include "k8s-mediamanager.fullname" . -}}
{{- $c := deepCopy $cfg -}}
{{- $_ := unset $c "enabled" -}}
{{- $_ = unset $c "resources" -}}
{{- $_ = unset $c "externalBaseUrl" -}}
{{- $_ = set $c "schema" 1 -}}
{{- $_ = set $c "appVersion" $supported -}}
{{- $_ = set $c "mode" $mode -}}
{{- $_ = set $c "auth" ($c.auth | default dict) -}}
{{- range $type, $spec := $c.arr -}}
{{- range $i, $inst := $spec.instances -}}
{{- $at := printf "cleanuparr.config.arr.%s.instances[%d]" $type $i -}}
{{- if $inst.fromChart -}}
{{- if not (has $type (list "sonarr" "radarr" "lidarr")) -}}
{{- fail (printf "%s.fromChart: only sonarr, radarr and lidarr are part of this chart" $at) -}}
{{- end -}}
{{- $app := index $v $type -}}
{{- if not $app.enabled -}}
{{- fail (printf "%s.fromChart: %s.enabled is false" $at $type) -}}
{{- end -}}
{{- if not (kindIs "invalid" $inst.apiKey) -}}
{{- fail (printf "%s.apiKey: fromChart takes it from %s.apiKey; remove one of them" $at $type) -}}
{{- end -}}
{{- with include "k8s-mediamanager.arr.apiKeyRef" $app -}}
{{- $ref := fromJson . -}}
{{- $_ := set $inst "apiKey" (dict "$file" (printf "/cleanuparr-secrets/%s/%s" $ref.name $ref.key)) -}}
{{- else -}}
{{- if or (not $app.apiKey) (hasPrefix "CHANGEME" (toString $app.apiKey)) -}}
{{- fail (printf "%s.fromChart: set %s.apiKey first" $at $type) -}}
{{- end -}}
{{- $_ := set $inst "apiKey" (toString $app.apiKey) -}}
{{- end -}}
{{- if kindIs "invalid" $inst.url -}}
{{- $_ := set $inst "url" (printf "http://%s-%s:%v%s" $fullname $type $app.service.port (trimSuffix "/" $app.ingress.path)) -}}
{{- end -}}
{{- if kindIs "invalid" $inst.externalUrl -}}
{{- $_ := set $inst "externalUrl" (include "k8s-mediamanager.cleanuparr.externalUrl" (dict "base" $base "values" $app)) -}}
{{- end -}}
{{- end -}}
{{- $_ := unset $inst "fromChart" -}}
{{- end -}}
{{- end -}}
{{- range $i, $client := $c.downloadClients -}}
{{- $at := printf "cleanuparr.config.downloadClients[%d]" $i -}}
{{- $from := toString ($client.fromChart | default "") -}}
{{- if eq $from "qbittorrent" -}}
{{- $qb := $v.qbittorrent -}}
{{- if not $qb.enabled -}}
{{- fail (printf "%s.fromChart: qbittorrent.enabled is false" $at) -}}
{{- end -}}
{{- if not (and $qb.config.auth.username (or $qb.config.auth.existingSecret $qb.config.auth.password)) -}}
{{- fail (printf "%s.fromChart: set qbittorrent.config.auth.username and .existingSecret (or .password) first" $at) -}}
{{- end -}}
{{- range $key := list "typeName" "host" "urlBase" "username" "password" -}}
{{- if not (kindIs "invalid" (index $client $key)) -}}
{{- fail (printf "%s.%s: fromChart: qbittorrent derives it from this chart; remove one of them" $at $key) -}}
{{- end -}}
{{- end -}}
{{- $_ := set $client "typeName" "qbittorrent" -}}
{{- $_ = set $client "host" (printf "http://%s-qbittorrent:%v" $fullname $qb.service.webui.port) -}}
{{- $_ = set $client "urlBase" "" -}}
{{- $_ = set $client "username" (toString $qb.config.auth.username) -}}
{{- /* The reconciler reads the password from the mounted Secret, so the desired state holds no secret. */ -}}
{{- $_ = set $client "password" (dict "$file" (printf "/cleanuparr-secrets/%s/%s" (include "k8s-mediamanager.qbittorrent.authSecretName" $) (include "k8s-mediamanager.qbittorrent.authPasswordKey" $))) -}}
{{- if kindIs "invalid" $client.externalUrl -}}
{{- $_ = set $client "externalUrl" (include "k8s-mediamanager.cleanuparr.externalUrl" (dict "base" $base "values" $qb)) -}}
{{- end -}}
{{- else if $from -}}
{{- fail (printf "%s.fromChart: %q is not a chart component; use qbittorrent or remove it" $at $from) -}}
{{- end -}}
{{- $_ := unset $client "fromChart" -}}
{{- end -}}
{{- if and $c.auth.passwordHash (not $c.auth.username) -}}
{{- fail "cleanuparr.config.auth.passwordHash is set without auth.username" -}}
{{- end -}}
{{- toJson $c -}}
{{- end }}

{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{/* arr-sync: the desired state as JSON. The chart adds what it knows itself: the  */}}
{{/* URL of an app and, with <app>.auth.existingSecret, the file of its key.        */}}
{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{- define "k8s-mediamanager.arrSync.desiredState" -}}
{{- $sync := .Values.arrSync -}}
{{- if not (has (toString $sync.mode) (list "plan" "apply")) -}}
{{- fail (printf "arrSync.mode must be plan or apply, got %v" $sync.mode) -}}
{{- end -}}
{{- if not $sync.apps -}}
{{- fail "arrSync.enabled needs at least one app in arrSync.apps" -}}
{{- end -}}
{{- /* As text, because --reuse-values lacks the key. */ -}}
{{- $refused := eq (toString $sync.importRefused) "true" -}}
{{- $out := dict "schema" 1 "search" $sync.search "accept" ($sync.accept | default list) "importRefused" $refused -}}
{{- range $name, $spec := $sync.apps -}}
{{- if not (has $name (list "lidarr" "prowlarr" "plex")) -}}
{{- fail (printf "arrSync.apps.%s: only lidarr, prowlarr and plex are supported" $name) -}}
{{- end -}}
{{- $app := index $.Values $name -}}
{{- if not $app.enabled -}}
{{- fail (printf "arrSync.apps.%s: %s.enabled is false" $name $name) -}}
{{- end -}}
{{- /* A version in the image tag must be the one the settings were tested with; a rolling tag cannot be compared. */ -}}
{{- $tag := regexFind "^v?[0-9]+(\\.[0-9]+)+" (toString ($app.image).tag) | trimPrefix "v" -}}
{{- if and $tag (ne $tag (toString $spec.version)) -}}
{{- fail (printf "arrSync.apps.%s.version is %v, but %s.image.tag is %s: run the contract test and raise both (README, Upgrading Lidarr, Prowlarr or Plex)" $name $spec.version $name $tag) -}}
{{- end -}}
{{- $state := deepCopy $spec -}}
{{- if not $state.url -}}
{{- $path := ternary "" (trimSuffix "/" (toString ($app.ingress).path)) (eq $name "plex") -}}
{{- $_ := set $state "url" (printf "http://%s-%s:%v%s" (include "k8s-mediamanager.fullname" $) $name $app.service.port $path) -}}
{{- end -}}
{{- if and (ne $name "plex") (not $state.apiKey) -}}
{{- $ref := include "k8s-mediamanager.arr.apiKeyRef" $app -}}
{{- if not $ref -}}
{{- fail (printf "arrSync.apps.%s.apiKey: set %s.auth.existingSecret, or name a file with {$file: /arr-secrets/<Secret>/<key>}" $name $name) -}}
{{- end -}}
{{- $ref = fromJson $ref -}}
{{- $_ := set $state "apiKey" (dict "$file" (printf "/arr-secrets/%s/%s" $ref.name $ref.key)) -}}
{{- end -}}
{{- $_ := set $out $name $state -}}
{{- end -}}
{{- $json := toJson $out -}}
{{- /* The desired state lies in a ConfigMap; the script refuses the same, but only when the job runs. */ -}}
{{- with regexFind "\"[^\"]*(?i:password|token|secret|apikey|cookie|passkey)\":\"[^\"]" $json -}}
{{- fail (printf "arrSync.apps: %s holds plain text; name a Secret file instead: {$file: /arr-secrets/<Secret>/<key>}" (regexFind "[^\"]+" .)) -}}
{{- end -}}
{{- $json -}}
{{- end }}

{{/* Name of the CronJob: Kubernetes allows 52 characters, because its Jobs add 11 */}}
{{- define "k8s-mediamanager.arrSync.name" -}}
{{- printf "%s-arr-sync" (include "k8s-mediamanager.fullname" . | trunc 43 | trimSuffix "-") -}}
{{- end }}

{{/* The Secrets the desired state refers to, as a JSON list */}}
{{- define "k8s-mediamanager.arrSync.secrets" -}}
{{- $out := list -}}
{{- range regexFindAll "\"/arr-secrets/[^/\"]+/" (include "k8s-mediamanager.arrSync.desiredState" .) -1 -}}
{{- $out = append $out (. | trimPrefix "\"/arr-secrets/" | trimSuffix "/") -}}
{{- end -}}
{{- $out | uniq | sortAlpha | toJson -}}
{{- end }}
