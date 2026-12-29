<!-- Local Duocron change: New Server on E2E Networks, see press/press/doctype/server/e2e_new.py -->
<template>
	<div class="mx-auto w-full max-w-3xl space-y-8 px-4 pb-24 pt-6 sm:px-5">
		<div v-if="run.status" class="rounded-md border p-4 text-base">
			<div v-if="run.status === 'running'" class="flex items-center gap-2">
				<Spinner class="w-4" />
				<span>Creating {{ run.title }}: {{ run.step }}</span>
			</div>
			<div v-else-if="run.status === 'failed'" class="text-ink-red-4">
				<p class="font-semibold">Creating {{ run.title }} failed</p>
				<p class="mt-1 text-p-base">{{ run.error }}</p>
			</div>
			<div v-else>
				<p class="font-semibold text-ink-gray-9">{{ run.title }} was created</p>
				<ul class="mt-1 list-disc pl-5 text-p-base text-ink-gray-7">
					<li v-for="note in run.notes" :key="note">{{ note }}</li>
				</ul>
			</div>
		</div>

		<div>
			<h2 class="text-base font-semibold text-ink-gray-9">Server name</h2>
			<FormControl v-model="title" class="mt-2" placeholder="Acme" />
		</div>

		<div>
			<h2 class="text-base font-semibold text-ink-gray-9">Region</h2>
			<div class="mt-2 grid grid-cols-2 gap-3">
				<button
					v-for="r in options.regions"
					:key="r.name"
					:class="choiceClass(region === r.name)"
					@click="region = r.name"
				>
					<span class="text-sm font-medium">{{ r.title }}</span>
				</button>
			</div>
		</div>

		<div v-for="role in roles" :key="role.key" class="space-y-3">
			<h2 class="text-base font-semibold text-ink-gray-9">{{ role.title }}</h2>
			<div>
				<p class="text-sm text-ink-gray-6">Category</p>
				<div class="mt-1 grid grid-cols-1 gap-3 sm:grid-cols-2">
					<button
						v-for="category in categories"
						:key="category"
						:class="choiceClass(categoryOf(role.key) === category)"
						@click="chooseCategory(role.key, category)"
					>
						<span class="text-sm font-medium">{{ category }}</span>
					</button>
				</div>
			</div>
			<div>
				<p class="text-sm text-ink-gray-6">Instance type</p>
				<div class="mt-1 grid grid-cols-1 gap-3 sm:grid-cols-3">
					<button
						v-for="series in seriesOf(categoryOf(role.key))"
						:key="series"
						:class="choiceClass(choice[role.key].series === series)"
						@click="chooseSeries(role.key, series)"
					>
						<span class="text-sm">
							<span class="font-medium">{{ series }}</span>
							<br />
							<span class="text-ink-gray-6">{{ options.series[series].title }}</span>
						</span>
					</button>
				</div>
			</div>
			<div>
				<p class="text-sm text-ink-gray-6">Plan</p>
				<FormControl
					v-model="choice[role.key].plan"
					type="select"
					class="mt-1"
					:options="planOptions(role.key)"
				/>
			</div>
		</div>

		<div class="rounded-md border p-4 text-base text-ink-gray-8">
			<div v-for="role in roles" :key="role.key" class="flex justify-between">
				<span>{{ role.title }} ({{ options.hostnames[role.doctype] }})</span>
				<span>{{ price(planOf(role.key)) }}</span>
			</div>
			<div v-if="options.proxy.needed" class="flex justify-between">
				<span>
					Proxy server ({{ options.hostnames['Proxy Server'] }},
					{{ options.proxy.plan }}), created once
				</span>
				<span>{{ price(proxyPlan) }}</span>
			</div>
			<div class="mt-2 flex justify-between border-t pt-2 font-semibold">
				<span>Total per month</span>
				<span>{{ total }}</span>
			</div>
			<p v-if="options.fetched" class="mt-2 text-sm text-ink-gray-5">
				Ubuntu 22.04. Prices per month, updated {{ options.fetched.slice(0, 16) }}.
			</p>
		</div>

		<p v-if="blocked" class="text-p-base text-ink-gray-7">{{ blocked }}</p>
		<Button
			variant="solid"
			class="w-full"
			label="Create servers"
			:disabled="Boolean(blocked)"
			:loading="$resources.create.loading"
			@click="confirmCreate"
		/>
	</div>
</template>

<script>
import { confirmDialog } from '../../utils/components'

export default {
	name: 'E2ENewServer',
	props: { options: { type: Object, required: true } },
	emits: ['reload'],
	data() {
		return {
			title: '',
			region: 'Chennai',
			choice: {
				app: { series: 'C3', plan: '' },
				db: { series: 'M3', plan: '' },
			},
			roles: [
				{ key: 'app', title: 'Application server', doctype: 'Server' },
				{ key: 'db', title: 'Database server', doctype: 'Database Server' },
			],
			timer: null,
		}
	},
	resources: {
		create() {
			return { url: 'press.press.doctype.server.e2e_new.create_e2e_servers' }
		},
	},
	computed: {
		run() {
			return this.options.last_run || {}
		},
		categories() {
			return [
				...new Set(Object.values(this.options.series).map((s) => s.category)),
			]
		},
		proxyPlan() {
			return (this.options.plans[this.region] || []).find(
				(p) => p.name === this.options.proxy.plan,
			)
		},
		total() {
			const plans = [this.planOf('app'), this.planOf('db')]
			if (this.options.proxy.needed) plans.push(this.proxyPlan)
			if (plans.some((plan) => !plan)) return '-'
			return this.money(plans.reduce((sum, plan) => sum + plan.price_inr, 0))
		},
		blocked() {
			if (!this.options.configured) {
				return 'To create servers, first save the E2E project ID, API key and a read-write API token in Press Settings.'
			}
			if (!this.options.regions.find((r) => r.name === this.region).can_create) {
				return 'Servers can be created in Chennai only: the management server and the image registry are on its private network.'
			}
			if (this.run.status === 'running') return 'A creation is already running.'
			const series = [this.choice.app.series, this.choice.db.series]
			if (series.some((s) => !this.options.series[s].creatable)) {
				return 'E1 plans come without a disk. Create such a server in the E2E console.'
			}
			const plans = [this.planOf('app'), this.planOf('db')]
			if (!this.title.trim() || plans.some((plan) => !plan)) {
				return 'Enter a name and choose both plans.'
			}
			if (plans.some((plan) => !plan.available)) {
				return 'E2E has none of a chosen plan available right now.'
			}
			return ''
		},
	},
	watch: {
		'run.status': {
			immediate: true,
			handler(status) {
				clearInterval(this.timer)
				if (status === 'running') {
					this.timer = setInterval(() => this.$emit('reload'), 10000)
				}
			},
		},
		region() {
			this.choice.app.plan = ''
			this.choice.db.plan = ''
		},
	},
	beforeUnmount() {
		clearInterval(this.timer)
	},
	methods: {
		choiceClass(selected) {
			return [
				'flex w-full items-center rounded-md border p-3 text-left text-base text-ink-gray-9',
				selected
					? 'border-outline-gray-5 ring-1 ring-gray-900'
					: 'border-outline-gray-3 bg-surface-white hover:bg-surface-gray-1',
			]
		},
		categoryOf(key) {
			return this.options.series[this.choice[key].series].category
		},
		seriesOf(category) {
			return Object.keys(this.options.series).filter(
				(s) => this.options.series[s].category === category,
			)
		},
		chooseCategory(key, category) {
			if (this.categoryOf(key) !== category) {
				this.chooseSeries(key, this.seriesOf(category)[0])
			}
		},
		chooseSeries(key, series) {
			this.choice[key] = { series, plan: '' }
		},
		plansOf(key) {
			return (this.options.plans[this.region] || [])
				.filter((p) => p.series === this.choice[key].series)
				.sort((a, b) => a.price_inr - b.price_inr)
		},
		planOptions(key) {
			return [
				{ label: 'Choose a plan', value: '' },
				...this.plansOf(key).map((p) => ({
					label: [
						p.name,
						`${p.vcpu} vCPU`,
						`${p.memory_gb} GB RAM`,
						p.disk_gb ? `${p.disk_gb} GB disk` : 'disk not included',
						`${this.money(p.price_inr)}/mo`,
						...(p.available ? [] : ['not available']),
					].join(' · '),
					value: p.name,
				})),
			]
		},
		planOf(key) {
			return this.plansOf(key).find((p) => p.name === this.choice[key].plan)
		},
		money(amount) {
			return this.$format.userCurrency(amount, 0)
		},
		price(plan) {
			return plan ? `${this.money(plan.price_inr)}/mo` : '-'
		},
		confirmCreate() {
			const app = this.planOf('app')
			const db = this.planOf('db')
			const hostnames = Object.values(this.options.hostnames)
			const names = hostnames
				.map((name) => `${name}.${this.options.domain}`)
				.join(', ')
			const sizes = [app.name, db.name]
			if (this.options.proxy.needed) sizes.push(this.options.proxy.plan)
			confirmDialog({
				title: 'Create servers on E2E',
				message: `
					This creates <b>${hostnames.length} paid servers</b> on E2E (${sizes.join(', ')},
					listed here at <b>${this.total} a month</b>), adds the DNS records ${names}, and installs
					Press on them. It takes a while; progress is shown on this page.<br><br>
					Press never deletes a server. To stop paying for one, delete it in the
					E2E console.
				`,
				primaryAction: {
					label: 'Create servers',
					variant: 'solid',
					onClick: ({ hide }) =>
						this.$resources.create
							.submit({
								title: this.title,
								app_plan: app.name,
								db_plan: db.name,
							})
							.then(() => {
								hide()
								this.$emit('reload')
							}),
				},
			})
		},
	},
}
</script>
