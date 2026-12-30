{{/* "true" when the settings job of Bindery or BookOrbit is on. Accepts: .context, .app */}}
{{- define "k8s-mediamanager.books.configEnabled" -}}
{{- $values := index .context.Values .app -}}
{{- if and ($values).enabled ($values.config).enabled }}true{{ end -}}
{{- end }}

{{/* Name of an app's settings CronJob, at most 52 characters: a long release name is cut, never the app's.       */}}
{{/* Accepts: .context, .app                                                                                    */}}
{{- define "k8s-mediamanager.books.jobName" -}}
{{- printf "%s-%s-config" (include "k8s-mediamanager.fullname" .context | trunc 35 | trimSuffix "-") .app -}}
{{- end }}

{{/* App version the settings script is written for, read from the script so the two cannot drift. Accepts: .context, .app */}}
{{- define "k8s-mediamanager.books.supportedVersion" -}}
{{- $line := regexFind (printf "SUPPORTED_%s = \"[0-9]+\\.[0-9]+\\.[0-9]+\"" (upper .app)) (.context.Files.Get "files/books/apply_config.py") -}}
{{- if not $line }}{{ fail "files/books/apply_config.py is missing from the chart package" }}{{ end -}}
{{- regexFind "[0-9]+\\.[0-9]+\\.[0-9]+" $line -}}
{{- end }}

{{/* "true" when the requests of BookOrbit go to Bindery; refuses values with which they cannot. Accepts: the root context */}}
{{- define "k8s-mediamanager.books.requestsEnabled" -}}
{{- $v := .Values.bookRequests -}}
{{- if ($v).enabled -}}
{{- range $app := list "bindery" "bookorbit" -}}
{{- if not (include "k8s-mediamanager.books.configEnabled" (dict "context" $ "app" $app)) -}}
{{- fail (printf "bookRequests needs %s.enabled and %s.config.enabled: the settings job makes its account" $app $app) -}}
{{- end -}}
{{- $name := (index ($v.accounts | default dict) $app | default dict).username -}}
{{- if not (and (kindIs "string" $name) $name) -}}
{{- fail (printf "bookRequests.accounts.%s.username must be a text, in quotes if it looks like a number" $app) -}}
{{- end -}}
{{- if not (index ($v.existingSecretKeys | default dict) $app) -}}
{{- fail (printf "bookRequests.existingSecretKeys.%s is empty" $app) -}}
{{- end -}}
{{- end -}}
{{- if not $v.existingSecret -}}
{{- fail "bookRequests needs bookRequests.existingSecret, the Secret with the passwords of its two accounts" -}}
{{- end -}}
{{- if not (and (kindIs "string" $v.library) (index (.Values.bookorbit.config.libraries | default dict) (toString $v.library))) -}}
{{- fail (printf "bookRequests.library: bookorbit.config.libraries has no %v" $v.library) -}}
{{- end -}}
{{- if not (kindIs "slice" ($v.originals | default list)) -}}
{{- fail (printf "bookRequests.originals is a list such as [fre, ger] or [any], got %v" $v.originals) -}}
{{- end -}}
{{- if or (not (kindIs "slice" ($v.originalOnly | default list))) (has "any" ($v.originalOnly | default list)) -}}
{{- fail (printf "bookRequests.originalOnly is a list of languages such as [fre], got %v" $v.originalOnly) -}}
{{- end -}}
{{- if lt (int $v.intervalSeconds) 10 -}}
{{- fail (printf "bookRequests.intervalSeconds is a number of seconds, 10 or more, got %v" $v.intervalSeconds) -}}
{{- end -}}
{{- if or (lt (int $v.perDay) 1) (gt (int $v.perDay) 10000) -}}
{{- fail (printf "bookRequests.perDay is a number from 1 to 10000, got %v" $v.perDay) -}}
{{- end -}}
true
{{- end -}}
{{- end }}

{{/* Reference to the file with the password of the requests account in .app, as JSON. Accepts: .context, .app */}}
{{- define "k8s-mediamanager.books.requestsPassword" -}}
{{- include "k8s-mediamanager.books.fileRef" (dict "name" "requests" "key" (index .context.Values.bookRequests.existingSecretKeys .app)) -}}
{{- end }}

{{/* Configuration of the helper that passes the requests on, as JSON. Accepts: the root context */}}
{{- define "k8s-mediamanager.books.requestsConfig" -}}
{{- $v := .Values.bookRequests -}}
{{- $config := dict "library" $v.library "intervalSeconds" (int $v.intervalSeconds) "originals" ($v.originals | default list) "originalOnly" ($v.originalOnly | default list) -}}
{{- range $app := list "bindery" "bookorbit" -}}
{{- $path := ternary (trimSuffix "/" $.Values.bindery.ingress.path) "" (eq $app "bindery") -}}
{{- $_ := set $config $app (dict
  "url" (printf "http://%s-%s:%v%s" (include "k8s-mediamanager.fullname" $) $app (index $.Values $app).service.port $path)
  "username" (index $v.accounts $app).username
  "password" (include "k8s-mediamanager.books.requestsPassword" (dict "context" $ "app" $app) | fromJson)) -}}
{{- end -}}
{{- toJson $config -}}
{{- end }}

{{/* Secret with Prowlarr's API key: the one Prowlarr itself reads (prowlarr.auth), prowlarr.existingSecret, else the */}}
{{/* one the chart renders from prowlarr.apiKey                                                                      */}}
{{- define "k8s-mediamanager.prowlarr.apiKeySecretName" -}}
{{- $own := include "k8s-mediamanager.arr.apiKeyRef" .Values.prowlarr | default "{}" | fromJson -}}
{{- $own.name | default .Values.prowlarr.existingSecret | default (printf "%s-prowlarr-api-key" (include "k8s-mediamanager.fullname" .)) -}}
{{- end }}

{{- define "k8s-mediamanager.prowlarr.apiKeySecretKey" -}}
{{- $own := include "k8s-mediamanager.arr.apiKeyRef" .Values.prowlarr | default "{}" | fromJson -}}
{{- $own.key | default (.Values.prowlarr.existingSecretKeys | default dict).apiKey | default "api_key" -}}
{{- end }}

{{/* Secrets the settings job of .app mounts, as a JSON list of {name, secret, keys, optional}. Accepts: .context, .app */}}
{{- define "k8s-mediamanager.books.secrets" -}}
{{- $v := .context.Values -}}
{{- $values := index $v .app -}}
{{- if not $values.existingSecret -}}
{{- fail (printf "%s.config needs %s.existingSecret, the Secret with the password of the admin account" .app .app) -}}
{{- end -}}
{{- $out := list -}}
{{- if eq .app "bindery" -}}
{{- $out = append $out (dict "name" "admin" "secret" $values.existingSecret "keys" (list $values.existingSecretKeys.adminPassword)) -}}
{{- if $v.qbittorrent.enabled -}}
{{- $out = append $out (dict "name" "qbittorrent" "secret" (include "k8s-mediamanager.qbittorrent.authSecretName" .context) "keys" (list (include "k8s-mediamanager.qbittorrent.authPasswordKey" .context))) -}}
{{- end -}}
{{- if $v.prowlarr.enabled -}}
{{- $out = append $out (dict "name" "prowlarr" "secret" (include "k8s-mediamanager.prowlarr.apiKeySecretName" .context) "keys" (list (include "k8s-mediamanager.prowlarr.apiKeySecretKey" .context))) -}}
{{- end -}}
{{- else -}}
{{- $out = append $out (dict "name" "admin" "secret" $values.existingSecret "keys" (list $values.existingSecretKeys.adminPassword $values.existingSecretKeys.setupToken)) -}}
{{- end -}}
{{- /* A site whose key has no name in the Secret is left out. */ -}}
{{- $names := values ($values.config.metadataSecretKeys | default dict) | compact -}}
{{- if and $values.config.metadataSecret $names -}}
{{- $out = append $out (dict "name" "metadata" "secret" $values.config.metadataSecret "keys" ($names | sortAlpha) "optional" true) -}}
{{- end -}}
{{- if include "k8s-mediamanager.books.requestsEnabled" .context -}}
{{- $out = append $out (dict "name" "requests" "secret" $v.bookRequests.existingSecret "keys" (list (index $v.bookRequests.existingSecretKeys .app))) -}}
{{- end -}}
{{- toJson $out -}}
{{- end }}

{{/* What both desired states share, as JSON; refuses an image the script is not written for. Accepts: .context, .app */}}
{{- define "k8s-mediamanager.books.baseState" -}}
{{- $values := index .context.Values .app -}}
{{- $supported := include "k8s-mediamanager.books.supportedVersion" . -}}
{{- $tag := toString $values.image.tag -}}
{{- if not (regexMatch (printf "^v?%s(@sha256:[0-9a-f]{64})?$" (replace "." "\\." $supported)) $tag) -}}
{{- fail (printf "%s.config supports version %s only, the image tag is %s: follow the README \"Upgrading Bindery and BookOrbit\" before a bump" .app $supported $tag) -}}
{{- end -}}
{{- $mode := toString ($values.config.mode | default "apply") -}}
{{- if not (has $mode (list "apply" "plan")) -}}
{{- fail (printf "%s.config.mode must be apply or plan, got %s" .app $mode) -}}
{{- end -}}
{{- toJson (dict "app" .app "appVersion" $supported "mode" $mode "url" (printf "http://%s-%s:%v" (include "k8s-mediamanager.fullname" .context) .app $values.service.port)) -}}
{{- end }}

{{/* Reference to a mounted Secret file, as JSON. Accepts: .name (of the mount), .key; optional: .optional */}}
{{- define "k8s-mediamanager.books.fileRef" -}}
{{- $ref := dict "$file" (printf "/secrets/%s/%s" .name .key) -}}
{{- if .optional }}{{ $_ := set $ref "optional" true }}{{ end -}}
{{- toJson $ref -}}
{{- end }}

{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{/* Bindery desired state (JSON, without secrets): bindery.config, with the    */}}
{{/* connections to this chart's qBittorrent and Prowlarr                       */}}
{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{- define "k8s-mediamanager.books.desiredState.bindery" -}}
{{- $v := .Values -}}
{{- $config := $v.bindery.config -}}
{{- $fullname := include "k8s-mediamanager.fullname" . -}}
{{- $state := include "k8s-mediamanager.books.baseState" (dict "context" . "app" "bindery") | fromJson -}}
{{- $_ := set $state "url" (printf "%s%s" $state.url (trimSuffix "/" $v.bindery.ingress.path)) -}}
{{- $_ = set $state "admin" (dict "username" $config.adminUsername "password" (include "k8s-mediamanager.books.fileRef" (dict "name" "admin" "key" $v.bindery.existingSecretKeys.adminPassword) | fromJson)) -}}
{{- range $key, $_ := $config.settings -}}
{{- if regexMatch "(?i)token|password|secret|api_?key" $key -}}
{{- fail (printf "bindery.config.settings.%s would be readable in a ConfigMap; put the value into bindery.config.metadataSecret" $key) -}}
{{- end -}}
{{- end -}}
{{- range $key := list "settings" "qualityProfiles" "metadataProfiles" "defaultQualityProfile" "defaultMetadataProfile" "indexers" "clearRefused" -}}
{{- if not (kindIs "invalid" (index $config $key)) }}{{ $_ := set $state $key (index $config $key) }}{{ end -}}
{{- end -}}
{{- if $config.metadataSecret -}}
{{- $keys := dict -}}
{{- range $setting, $key := (dict "hardcover.api_token" $config.metadataSecretKeys.hardcover "googlebooks.apiKey" $config.metadataSecretKeys.googleBooks) -}}
{{- if $key -}}
{{- $_ := set $keys $setting (include "k8s-mediamanager.books.fileRef" (dict "name" "metadata" "key" $key "optional" true) | fromJson) -}}
{{- end -}}
{{- end -}}
{{- $_ := set $state "secretSettings" $keys -}}
{{- end -}}
{{- if $v.qbittorrent.enabled -}}
{{- $categories := list -}}
{{- range (include "k8s-mediamanager.importers" . | fromJsonArray) }}{{ if eq .app "bindery" }}{{ $categories = .categories }}{{ end }}{{ end -}}
{{- $_ := set $state "downloadClient" (dict
  "name" "qBittorrent" "type" "qbittorrent" "host" (printf "%s-qbittorrent" $fullname) "port" $v.qbittorrent.service.webui.port
  "useSsl" false "urlBase" "" "username" (toString $v.qbittorrent.config.auth.username)
  "password" (include "k8s-mediamanager.books.fileRef" (dict "name" "qbittorrent" "key" (include "k8s-mediamanager.qbittorrent.authPasswordKey" .)) | fromJson)
  "category" (index $categories 0) "categoryAudiobook" (index $categories 1) "pathRemap" "" "priority" 0
  "enabled" true "enabledForBooks" true "enabledForAudiobooks" true "removeOnImport" false) -}}
{{- end -}}
{{- /* Prowlarr's own seed limits would win over those of the qBittorrent category. A time without a limit is null,
which also takes an earlier one away: Bindery knows -1 only for the ratio. */ -}}
{{- $indexers := dict -}}
{{- with $v.bindery.shareLimits -}}
{{- $limits := include "k8s-mediamanager.shareLimits" (dict "app" "bindery" "limits" .) | fromJson -}}
{{- $indexers = dict "seedRatio" $limits.ratio "seedTimeMinutes" nil "inactiveSeedTimeMinutes" nil -}}
{{- if gt $limits.seedingMinutes 0.0 }}{{ $_ := set $indexers "seedTimeMinutes" (int $limits.seedingMinutes) }}{{ end -}}
{{- if gt $limits.inactiveSeedingMinutes 0.0 }}{{ $_ := set $indexers "inactiveSeedTimeMinutes" (int $limits.inactiveSeedingMinutes) }}{{ end -}}
{{- end -}}
{{- range $key, $value := $config.indexerDefaults }}{{ $_ := set $indexers $key $value }}{{ end -}}
{{- $_ = set $state "indexerDefaults" $indexers -}}
{{- if $v.prowlarr.enabled -}}
{{- $_ := set $state "prowlarr" (dict
  "name" "Prowlarr" "url" (printf "http://%s-prowlarr:%v%s" $fullname $v.prowlarr.service.port (trimSuffix "/" $v.prowlarr.ingress.path))
  "apiKey" (include "k8s-mediamanager.books.fileRef" (dict "name" "prowlarr" "key" (include "k8s-mediamanager.prowlarr.apiKeySecretKey" .)) | fromJson)
  "enabled" true "syncOnStartup" false) -}}
{{- end -}}
{{- if include "k8s-mediamanager.books.requestsEnabled" . -}}
{{- $_ := set $state "settings" (mergeOverwrite (dict "requests.max_pending_per_user" $v.bookRequests.perDay) (deepCopy ($config.settings | default dict))) -}}
{{- $_ = set $state "requests" (dict "username" $v.bookRequests.accounts.bindery.username
  "password" (include "k8s-mediamanager.books.requestsPassword" (dict "context" . "app" "bindery") | fromJson)) -}}
{{- end -}}
{{- toJson $state -}}
{{- end }}

{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{/* BookOrbit desired state (JSON, without secrets): bookorbit.config, with    */}}
{{/* the enabled metadata add-ons and libraryDefaults merged into each library  */}}
{{/* ────────────────────────────────────────────────────────────────────────── */}}
{{- define "k8s-mediamanager.books.desiredState.bookorbit" -}}
{{- $v := .Values.bookorbit -}}
{{- $config := $v.config -}}
{{- $state := include "k8s-mediamanager.books.baseState" (dict "context" . "app" "bookorbit") | fromJson -}}
{{- $_ := set $state "admin" (dict "username" $config.adminUsername "name" "Administrator" "email" $config.adminEmail
  "password" (include "k8s-mediamanager.books.fileRef" (dict "name" "admin" "key" $v.existingSecretKeys.adminPassword) | fromJson)
  "setupToken" (include "k8s-mediamanager.books.fileRef" (dict "name" "admin" "key" $v.existingSecretKeys.setupToken) | fromJson)) -}}
{{- range $key := list "appSettings" "apiKeys" "startingPermissions" "newUserLibraries" "metadata" "autoFetch" "dock" "refreshNewBooksDays" "refreshAllBooksDays" -}}
{{- if not (kindIs "invalid" (index $config $key)) }}{{ $_ := set $state $key (index $config $key) }}{{ end -}}
{{- end -}}
{{- $providers := deepCopy ($config.providers | default dict) -}}
{{- range $name, $provider := $providers -}}
{{- if or ($provider).apiKey ($provider).cookie -}}
{{- fail (printf "bookorbit.config.providers.%s holds a key or cookie, which would be readable in a ConfigMap; put keys into bookorbit.config.metadataSecret and a cookie into BookOrbit itself" $name) -}}
{{- end -}}
{{- end -}}
{{- if $config.metadataSecret -}}
{{- range $provider, $key := $config.metadataSecretKeys -}}
{{- if and $key (hasKey $providers $provider) -}}
{{- $_ := set (get $providers $provider) "apiKey" (include "k8s-mediamanager.books.fileRef" (dict "name" "metadata" "key" $key "optional" true) | fromJson) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $_ = set $state "providers" $providers -}}
{{- $addons := dict -}}
{{- range $name, $provider := ($v.metadataProviders | default dict) -}}
{{- if $provider.enabled -}}
{{- /* One lookup is up to four requests to the source, too much for the default of 10 s. */ -}}
{{- $_ := set $addons $name (dict "baseUrl" (printf "http://%s-bookorbit-%s:8080" (include "k8s-mediamanager.fullname" $) $name) "timeoutMs" 30000) -}}
{{- end -}}
{{- end -}}
{{- $_ = set $state "externalProviders" $addons -}}
{{- $mounts := list -}}
{{- range $v.mediaSubPaths }}{{ $mounts = append $mounts (trimSuffix "/" .mountPath) }}{{ end -}}
{{- $libraries := dict -}}
{{- range $name, $library := ($config.libraries | default dict) -}}
{{- if $library -}}
{{- range $folder := $library.folders -}}
{{- $mounted := false -}}
{{- range $mounts }}{{ if or (eq . $folder) (hasPrefix (printf "%s/" .) $folder) }}{{ $mounted = true }}{{ end }}{{ end -}}
{{- if not $mounted -}}
{{- fail (printf "bookorbit.config.libraries.%s: the folder %s is on no bookorbit.mediaSubPaths mount" $name $folder) -}}
{{- end -}}
{{- end -}}
{{- $_ := set $libraries $name (mergeOverwrite (deepCopy ($config.libraryDefaults | default dict)) (deepCopy $library)) -}}
{{- end -}}
{{- end -}}
{{- $_ = set $state "libraries" $libraries -}}
{{- if include "k8s-mediamanager.books.requestsEnabled" . -}}
{{- $_ := set $state "requests" (mergeOverwrite (deepCopy .Values.bookRequests.accounts.bookorbit) (dict "library" .Values.bookRequests.library
  "password" (include "k8s-mediamanager.books.requestsPassword" (dict "context" . "app" "bookorbit") | fromJson))) -}}
{{- end -}}
{{- toJson $state -}}
{{- end }}

{{/* Pod template spec of a settings job. Accepts: .context, .app, .args (list) */}}
{{- define "k8s-mediamanager.books.podSpec" -}}
{{- $v := .context.Values -}}
{{- $secrets := include "k8s-mediamanager.books.secrets" (dict "context" .context "app" .app) | fromJsonArray -}}
restartPolicy: Never
automountServiceAccountToken: false
enableServiceLinks: false
{{- if $v.serviceAccount.create }}
serviceAccountName: {{ include "k8s-mediamanager.serviceAccountName" .context }}
{{- end }}
securityContext:
  {{- include "k8s-mediamanager.podSecurityContext" .context | nindent 2 }}
containers:
  - name: settings
    image: "{{ $v.global.pythonImage.repository }}:{{ $v.global.pythonImage.tag }}"
    imagePullPolicy: {{ $v.global.pythonImage.pullPolicy }}
    command: ["python3", "-I", "-B", "/scripts/apply_config.py", "--desired", "/desired/{{ .app }}.json"]
    {{- with .args }}
    args: {{ toJson . }}
    {{- end }}
    securityContext:
      {{- include "k8s-mediamanager.containerSecurityContext" . | nindent 6 }}
    resources:
      {{- toYaml (index $v .app).config.resources | nindent 6 }}
    volumeMounts:
      - name: scripts
        mountPath: /scripts
        readOnly: true
      - name: desired
        mountPath: /desired
        readOnly: true
      {{- range $secrets }}
      - name: secret-{{ .name }}
        mountPath: /secrets/{{ .name }}
        readOnly: true
      {{- end }}
volumes:
  {{- /* 292 = 0444, 288 = 0440: the Secrets are readable only through fsGroup. */}}
  - name: scripts
    configMap:
      name: {{ include "k8s-mediamanager.fullname" .context }}-books-config-script
      defaultMode: 292
  - name: desired
    configMap:
      name: {{ include "k8s-mediamanager.fullname" .context }}-{{ .app }}-config
      defaultMode: 292
  {{- range $secrets }}
  - name: secret-{{ .name }}
    secret:
      secretName: {{ .secret }}
      defaultMode: 288
      {{- if .optional }}
      optional: true
      {{- end }}
      items:
        {{- range .keys }}
        - key: {{ . }}
          path: {{ . }}
        {{- end }}
  {{- end }}
{{- end }}

{{/* Job spec of a settings run. Accepts: .context, .app, .args (list) */}}
{{- define "k8s-mediamanager.books.jobSpec" -}}
backoffLimit: 3
activeDeadlineSeconds: 3600
ttlSecondsAfterFinished: 86400
{{- /* An invalid setting or a refused password fails the same way again, and repeated logins lock the account. */}}
podFailurePolicy:
  rules:
    - action: FailJob
      onExitCodes:
        containerName: settings
        operator: In
        values: [2, 3, 4]
template:
  metadata:
    {{- /* Without the release labels: tools that wait for the release's pods would wait for a failed run too. */}}
    labels:
      app: {{ .app }}-config
  spec:
    {{- include "k8s-mediamanager.books.podSpec" . | nindent 4 }}
{{- end }}
