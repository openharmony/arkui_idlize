/*
 * Copyright (c) 2024-2025 Huawei Device Co., Ltd.
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

import { copyFileSync, existsSync, mkdirSync, readdirSync, readFileSync, rmSync } from 'node:fs'
import { basename, join, parse, resolve } from 'node:path'
import {
    Package,
    IDLIZE_HOME,
    external_packages,
    idlize_packages,
} from '../utils.mjs'

const all_packages = [
    ...external_packages,
    ...idlize_packages,
]
const koalaui_dependencies = [
    "@koalaui/compat",
    "@koalaui/common",
    "@koalaui/interop",
    "@koalaui/libarkts"
]
const idlizer_dependencies = [
    "@idlizer/core",
    "@idlizer/interfaces",
    "@idlizer/libohos",
    "@idlizer/etsgen",
    "@idlizer/arkgen",
    "@idlizer/runner"
]

function findPackage(name, packages) {
    const pkg = packages.find(it => it.name() === name)
    if (!pkg) {
        throw new Error(`Package ${name} is not available for bundling`)
    }
    return pkg
}

function mangleVersion(version, manglePanda) {
    if (manglePanda) {
        const pandaSdk = new Package(process.env.PANDA_SDK_PATH ?? join(IDLIZE_HOME, './external/incremental/tools/panda/node_modules/@panda/sdk'))
        const pandaVersion = pandaSdk.version()
        return `${version}-panda-${pandaVersion}`
    }
    return version
}

function applyVersions(dependencies, versions, packages) {
    for (const dependency of dependencies) {
        const pkg = findPackage(dependency, packages)
        pkg.write('version', versions[pkg.name()])
        for (const field of ['dependencies', 'devDependencies', 'optionalDependencies', 'peerDependencies']) {
            const subDependencies = pkg.read(field)
            if (subDependencies) {
                for (const subDependency in subDependencies) {
                    if (!(subDependency in versions))
                        continue
                    subDependencies[subDependency] = versions[subDependency]
                }
                pkg.write(field, subDependencies)
            }
        }
    }
}

// @koalaui/libarkts is produced by ace_ets2bundle and installed into
// node_modules from its archive, never resolved from a registry. The idlizer
// manifests therefore declare it as an optional peer dependency, which is the
// only way to keep npm from fetching it: npm has no setting that requires a
// peer to be present without resolving it. The bundle pins the exact version
// of the archive that was installed and requires it again, so that a consumer
// which does not supply libarkts fails at install time.
function installedKoalauiVersion() {
    const manifest = join(IDLIZE_HOME, 'node_modules', '@koalaui', 'libarkts', 'package.json')
    if (!existsSync(manifest)) {
        throw new Error(`@koalaui/libarkts is not installed: ${manifest} is missing. ` +
            'Install the archive built by ace_ets2bundle first: npm i --no-save /path/to/libarkts.tgz')
    }
    const version = JSON.parse(readFileSync(manifest, 'utf-8')).version
    if (typeof version !== 'string' || version.length === 0) {
        throw new Error(`${manifest} does not declare a version`)
    }
    return version
}

function requirePackedKoalaPeers(dependencies, packages) {
    for (const dependency of dependencies) {
        const pkg = findPackage(dependency, packages)
        const meta = pkg.read('peerDependenciesMeta')
        if (!meta) continue
        let changed = false
        for (const name in meta) {
            if (koalaui_dependencies.includes(name)) {
                delete meta[name]
                changed = true
            }
        }
        if (changed) pkg.write('peerDependenciesMeta', meta)
    }
}

export function bundle(bundleVersion, bundleOut, options) {
    bundleOut = resolve(process.env.IDLIZE_BUNDLE_OUT ?? bundleOut ?? join(IDLIZE_HOME, "bundle"))

    if (bundleOut === parse(bundleOut).root || bundleOut === IDLIZE_HOME ||
        existsSync(join(bundleOut, 'package.json'))) {
        throw new Error(`Refusing to clean unsafe bundle output directory: ${bundleOut}`)
    }

    // When the koalaui packages are not packed, their version is the one
    // installed in this tree rather than a value passed on the command line.
    const newVersion = mangleVersion(bundleVersion, options.pandaVersion)
    const koalauiVersion = options.idlizerOnly ? installedKoalauiVersion() : newVersion
    const allDependencies = [
        ...koalaui_dependencies,
        ...idlizer_dependencies,
    ]
    const bundlableDependencies = options.idlizerOnly ? idlizer_dependencies : allDependencies
    const availablePackages = options.idlizerOnly ? idlize_packages : all_packages
    const packageSnapshots = allDependencies.flatMap(dep => {
        if (options.idlizerOnly && koalaui_dependencies.includes(dep)) {
            return []
        }
        const pkg = findPackage(dep, availablePackages)
        return [{
            snapshot: pkg.snapshot(),
            package: pkg
        }]
    })
    const newVersions = allDependencies.reduce((versions, dep) => {
        versions[dep] = koalaui_dependencies.includes(dep) ? koalauiVersion : newVersion
        return versions
    }, {})
    try {
        applyVersions(bundlableDependencies, newVersions, availablePackages)
        requirePackedKoalaPeers(bundlableDependencies, availablePackages)
        console.log("Compiling dependencies..")
        bundlableDependencies.forEach(dep => {
            const pkg = findPackage(dep, availablePackages)
            console.log(`compiling ${pkg.name()}..`)
            pkg.compile()
        })

        console.log("Packing..")
        rmSync(bundleOut, { recursive: true, force: true })
        mkdirSync(bundleOut, { recursive: true })
        bundlableDependencies.forEach(dep => {
            const pkg = findPackage(dep, availablePackages)
            console.log(`packing ${pkg.name()}..`)
            const packPath = pkg.pack()
            copyFileSync(packPath, join(bundleOut, basename(packPath)))
            rmSync(packPath)
        })
        const outputFiles = readdirSync(bundleOut).sort()
        if (outputFiles.length !== bundlableDependencies.length ||
            outputFiles.some(file => !file.endsWith('.tgz'))) {
            throw new Error(`Unexpected bundle contents: ${outputFiles.join(', ')}`)
        }

        console.log(`All done! Bundle saved to ${bundleOut}`)
    } finally {
        packageSnapshots.forEach(record => {
            record.package.restore(record.snapshot)
        })
    }
}
