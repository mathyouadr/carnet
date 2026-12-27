use carnet_desktop_core::discover::*;
fn main() {
    let t = std::time::Instant::now();
    let local = local_addresses();
    println!("local {:?}", local);
    println!("{:?} in {:?}", scan(&hosts(&local), &PORTS), t.elapsed());
}
