## Developing with Visual Studio Code + devcontainer

The easiest way to get started with custom integration development is to use Visual Studio Code with devcontainers. This approach will create a preconfigured development environment with all the tools you need.

In the container you will have a dedicated Home Assistant core instance running with your custom component code. You can configure this instance by updating the `./config/configuration.yaml` file.

**Prerequisites**

- [git](https://git-scm.com/book/en/v2/Getting-Started-Installing-Git)
- Docker
  - For Linux, macOS, or Windows 10 Pro/Enterprise/Education use the [current release version of Docker](https://docs.docker.com/install/)
  - Windows 10 Home requires [WSL 2](https://docs.microsoft.com/windows/wsl/wsl2-install) and the current Edge version of Docker Desktop (see instructions [here](https://docs.docker.com/docker-for-windows/wsl-tech-preview/)). This can also be used for Windows Pro/Enterprise/Education.
- [Visual Studio code](https://code.visualstudio.com/)
- [Remote - Containers (VSC Extension)][extension-link]

[More info about requirements and devcontainer in general](https://code.visualstudio.com/docs/remote/containers#_getting-started)

[extension-link]: https://marketplace.visualstudio.com/items?itemName=ms-vscode-remote.remote-containers

**Getting started:**

1. Fork the repository.
2. Clone the repository to your computer.
3. Open the repository using Visual Studio code.

When you open this repository with Visual Studio code you are asked to "Reopen in Container", this will start the build of the container.

_If you don't see this notification, open the command palette and select `Remote-Containers: Reopen Folder in Container`._

### Step by Step debugging

With the development container,
you can test your custom component in Home Assistant with step by step debugging.

Launch the debugger with the existing debugging configuration `Home Assistant`.

### Working on rivian-python-client at the same time

To change the client library and the integration together, clone
[rivian-python-client](https://github.com/bretterer/rivian-python-client) next to this
repository:

```
Code/
├── home-assistant-rivian/
└── rivian-python-client/
```

Then choose **Reopen in Container** and pick **Home Assistant integration development
(local rivian-python-client)**. If you are already in a container, run **Dev Containers:
Rebuild Container** first. This container mounts the client at
`/workspaces/rivian-python-client` and installs it in editable mode
(`.devcontainer/use-local-client`):

- A change to either repository takes effect the next time Home Assistant restarts.
  You don't need to reinstall anything.
- The client is installed under the version that `manifest.json` pins. Home Assistant
  sees that its requirement is met and doesn't replace the client with the PyPI
  release, so the usual **Run Home Assistant** task and **Home Assistant** debugger work
  as they are.
- After the manifest's pin changes, or when the client gains a dependency, run the
  **Use local rivian-python-client** task.
- To have both repositories in one window, open
  `.devcontainer/local-client/rivian.code-workspace` in the container (**File → Open
  Workspace from File…**). The window reloads in the same container with both
  folders, and **File → Open Recent** lists it as a Dev Container workspace for next
  time. Breakpoints in the client work, because the debugger already steps into
  library code.

To go back to the PyPI client, reopen in the default container.
