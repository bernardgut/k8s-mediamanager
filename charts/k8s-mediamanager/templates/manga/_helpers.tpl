{{/* "true" when the manga job is on; refuses values with which it cannot work. Accepts: the root context */}}
{{- define "k8s-mediamanager.manga.enabled" -}}
{{- $v := .Values.manga -}}
{{- if ($v).enabled -}}
{{- if not .Values.qbittorrent.enabled }}{{ fail "manga needs qbittorrent.enabled" }}{{ end -}}
{{- if not (has (toString $v.mode) (list "apply" "plan")) -}}
{{- fail (printf "manga.mode must be apply or plan, got %v" $v.mode) -}}
{{- end -}}
{{- if not (regexMatch "^https://[a-z0-9.-]+/?$" (toString $v.url)) -}}
{{- fail (printf "manga.url must be https:// and a host name, got %v" $v.url) -}}
{{- end -}}
{{- if not (regexMatch "^[1-9][0-9]{0,2}$" (include "k8s-mediamanager.manga.newPerRun" .)) -}}
{{- fail (printf "manga.newPerRun must be a number of 1 or more, got %v" $v.newPerRun) -}}
{{- end -}}
{{- if ne (empty ($v.image).repository) (empty ($v.image).tag) -}}
{{- fail "manga.image needs both repository and tag" -}}
{{- end -}}
{{- $names := list -}}
{{- range $i, $series := ($v.series | default list) -}}
{{- $name := ($series).name -}}
{{- /* The name is a folder in the library; YAML reads a title like 86 as a number. */ -}}
{{- if not (and (kindIs "string" $name) (regexMatch "^[^/\\\\.\\s]([^/\\\\]*[^/\\\\\\s])?$" $name)) -}}
{{- fail (printf "manga.series[%d].name must be a text without slashes, in quotes if it looks like a number, got %v" $i $name) -}}
{{- end -}}
{{- /* With an original title there is a second set, which the job names like this. */ -}}
{{- range ternary (list $name (printf "%s (Japanese)" $name)) (list $name) (not (empty $series.original)) -}}
{{- if has . $names }}{{ fail (printf "manga.series: %s is there twice" .) }}{{ end -}}
{{- $names = append $names . -}}
{{- end -}}
{{- $unknown := without (keys $series) "name" "names" "search" "from" "edition" "original" -}}
{{- if $unknown }}{{ fail (printf "manga.series: %s has an unknown key %s" $name (join ", " $unknown)) }}{{ end -}}
{{- if and (hasKey $series "from") (not (regexMatch "^(0|[1-9][0-9]{0,2})$" (toString $series.from))) -}}
{{- fail (printf "manga.series: from of %s must be a number, got %v" $name $series.from) -}}
{{- end -}}
{{- if and $series.names (not (kindIs "slice" $series.names)) }}{{ fail (printf "manga.series: names of %s must be a list" $name) }}{{ end -}}
{{- range concat ($series.names | default list) (compact (list $series.search $series.edition $series.original)) -}}
{{- if not (kindIs "string" .) }}{{ fail (printf "manga.series: put %v of %s in quotes, it is read as a number" . $name) }}{{ end -}}
{{- end -}}
{{- end -}}
true
{{- end -}}
{{- end }}

{{/* How many new series a run begins; `helm upgrade --reuse-values` keeps old defaults, which lack it */}}
{{- define "k8s-mediamanager.manga.newPerRun" -}}
{{- ternary 2 .Values.manga.newPerRun (kindIs "invalid" .Values.manga.newPerRun) -}}
{{- end }}

{{/* Image of the job, as JSON. Only packs of Japanese volumes need the programs that qBittorrent's image has. Accepts: the root context */}}
{{- define "k8s-mediamanager.manga.image" -}}
{{- $image := .Values.global.pythonImage -}}
{{- range .Values.manga.series -}}
{{- if .original }}{{ $image = $.Values.qbittorrent.image }}{{ end -}}
{{- end -}}
{{- /* `helm upgrade --reuse-values` keeps old defaults, which lack this key. */ -}}
{{- if (.Values.manga.image).repository }}{{ $image = .Values.manga.image }}{{ end -}}
{{- toJson $image -}}
{{- end }}

{{/* Name of the CronJob, at most 52 characters */}}
{{- define "k8s-mediamanager.manga.name" -}}
{{- printf "%s-manga" (include "k8s-mediamanager.fullname" . | trunc 46 | trimSuffix "-") -}}
{{- end }}

{{/* What the job reads, as JSON without secrets: apps, folders as qBittorrent and as the job sees them, series */}}
{{- define "k8s-mediamanager.manga.config" -}}
{{- $v := .Values.manga -}}
{{- $fullname := include "k8s-mediamanager.fullname" . -}}
{{- $volume := include "k8s-mediamanager.volumeRef" (dict "volume" $v.dataVolume "where" "manga.dataVolume") -}}
{{- $mount := trimSuffix "/" $v.dataMountPath -}}
{{- $series := list -}}
{{- range $v.series -}}
{{- $entry := deepCopy . -}}
{{- if hasKey . "from" }}{{ $_ := set $entry "from" (int .from) }}{{ end -}}
{{- $series = append $series $entry -}}
{{- end -}}
{{- toJson (dict
  "mode" $v.mode
  "downloads" (printf "%s/%s" $mount (trimSuffix "/" .Values.sharedStorage.subPaths.downloads))
  "library" (printf "%s/%s" $mount (trimSuffix "/" $v.libraryPath))
  "minSeeders" (int $v.minSeeders) "giveUpDays" (int $v.giveUpDays) "waitMinutes" (int $v.waitMinutes)
  "newPerRun" (include "k8s-mediamanager.manga.newPerRun" . | int)
  "url" $v.url
  "qbittorrent" (dict
    "url" (printf "http://%s-qbittorrent:%v" $fullname .Values.qbittorrent.service.webui.port)
    "username" (toString .Values.qbittorrent.config.auth.username)
    "passwordFile" (printf "/secrets/qbittorrent/%s" (include "k8s-mediamanager.qbittorrent.authPasswordKey" .))
    "category" "manga-job" "downloads" (include "k8s-mediamanager.downloadsMountPath" $volume))
  "series" $series) -}}
{{- end }}
