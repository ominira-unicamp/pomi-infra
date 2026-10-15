group "default" {
  targets = ["data", "app", "notifier", "migrate"]
}

target "data" {
  context = "."
  dockerfile = "Dockerfile"
  target = "data"
}

target "app" {
  context = "."
  dockerfile = "Dockerfile"
  target = "app"
}

target "notifier" {
  context = "."
  dockerfile = "Dockerfile"
  target = "notifier"
}

target "migrate" {
  context = "."
  dockerfile = "Dockerfile"
  target = "migrate"
}

